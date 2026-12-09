from __future__ import annotations

import urllib.error
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import RLock
from typing import Any
from uuid import uuid4

from shared.audit.integrity import (
    CHAIN_GENESIS_HASH,
    DEFAULT_AUDIT_INTEGRITY_KEY_ID,
    DEFAULT_AUDIT_SIGNATURE_ALG,
    DEFAULT_AUDIT_SIGNATURE_VERSION,
    DEFAULT_AUDIT_WORM_SINK_ID,
    AuditChainVerification,
    AuditImmutabilityError,
    attach_audit_event_integrity,
    sha256_hex,
    verify_audit_chain,
)
from shared.audit.worm import (
    AuditWormReceipt,
    AuditWormSink,
    AuditWormSinkError,
    GcsWormEvidenceSink,
)


class AuditWormWriteUnresolvedError(AuditWormSinkError):
    """Raised when a WORM write fails and exact readback/recovery cannot prove absence.

    The affected integrity-stamped event(s) stay reserved at the chain tail in
    :class:`InMemoryAuditLog` with their original ``event_id``, ``sequence``,
    ``previous_hash``, and ``event_hash`` so later exact readback/recovery can
    confirm or finish writing the same immutable object without forking the
    chain or treating an unknown write outcome as absent.
    """

    def __init__(self, message: str, *, events: tuple[AuditEvent, ...] = ()) -> None:
        super().__init__(message)
        self.events = events


_GCS_CONFIRMED_PRE_CREATE_HTTP_CODES = frozenset(
    {302, 400, 401, 403, 404, 405, 411, 413, 422, 429}
)


def _receipt_matches_event(receipt: Any, event: AuditEvent, sink: AuditWormSink) -> bool:
    if receipt is None:
        return False
    expected_checksum = sha256_hex(event.to_dict())
    return (
        getattr(receipt, "record_type", None) == "audit-events"
        and getattr(receipt, "record_id", None) == event.event_id
        and getattr(receipt, "sink_id", None) == sink.sink_id
        and getattr(receipt, "checksum", None) == expected_checksum
        and bool(getattr(receipt, "object_uri", None))
    )


def _is_gcs_confirmed_not_written(exc: BaseException) -> bool:
    if not isinstance(exc, AuditWormSinkError):
        return False
    msg = str(exc)
    if "GCS WORM sink requires ODP_AUDIT_WORM_GCS_TOKEN" in msg:
        return True
    cause = exc.__cause__
    if (
        isinstance(cause, urllib.error.HTTPError)
        and "GCS WORM write failed with HTTP " in msg
        and cause.code in _GCS_CONFIRMED_PRE_CREATE_HTTP_CODES
    ):
        return True
    return False


def _should_attempt_gcs_412_recovery(exc: BaseException) -> bool:
    """Return True when a GCS write failure may have created the object before failing."""
    if not isinstance(exc, AuditWormSinkError):
        return False
    msg = str(exc)
    if (
        "Existing GCS WORM object" in msg
        or "GCS WORM recovery" in msg
        or "Audit workload identity token is unavailable" in msg
    ):
        return False
    return not isinstance(exc.__cause__, urllib.error.HTTPError)


def _write_or_classify_staged_event(
    sink: AuditWormSink,
    event: AuditEvent,
) -> tuple[str, BaseException | None]:
    """Write ``event`` to ``sink`` and classify failures into written/absent/unresolved."""
    try:
        receipt = sink.write_audit_event(event)
    except BaseException as exc:
        lookup = getattr(sink, "lookup_audit_event", None)
        if callable(lookup):
            try:
                recovered = lookup(event)
            except BaseException as lookup_exc:
                return "unresolved", lookup_exc
            if recovered is None:
                return "confirmed_not_written", exc
            if _receipt_matches_event(recovered, event, sink):
                return "confirmed_written", None
            return (
                "unresolved",
                AuditWormSinkError("WORM readback receipt differs from the staged audit event"),
            )

        if isinstance(sink, GcsWormEvidenceSink):
            if _is_gcs_confirmed_not_written(exc):
                return "confirmed_not_written", exc
            if _should_attempt_gcs_412_recovery(exc):
                try:
                    recovered = sink.write_audit_event(event)
                except BaseException as recovery_exc:
                    return "unresolved", recovery_exc
                if _receipt_matches_event(recovered, event, sink):
                    return "confirmed_written", None
                return (
                    "unresolved",
                    AuditWormSinkError(
                        "GCS WORM recovery receipt differs from the staged audit event"
                    ),
                )
            return "unresolved", exc

        # Sink exposes no exact readback/lookup method: never assume absence.
        return "unresolved", exc

    if isinstance(receipt, AuditWormReceipt) and not _receipt_matches_event(receipt, event, sink):
        return (
            "unresolved",
            AuditWormSinkError("WORM write receipt differs from the staged audit event"),
        )
    return "confirmed_written", None


def _resolve_unresolved_event(
    sink: AuditWormSink,
    event: AuditEvent,
    *,
    write_if_absent: bool = True,
) -> tuple[str, BaseException | None]:
    """Resolve an already-stamped unresolved event via the sink's own readback/recovery."""
    lookup = getattr(sink, "lookup_audit_event", None)
    if callable(lookup):
        try:
            existing = lookup(event)
        except BaseException as lookup_exc:
            return "unresolved", lookup_exc
        if existing is not None:
            if _receipt_matches_event(existing, event, sink):
                return "confirmed_written", None
            return (
                "unresolved",
                AuditWormSinkError("WORM readback receipt differs from the unresolved audit event"),
            )
        if not write_if_absent:
            return "confirmed_not_written", None
        try:
            receipt = sink.write_audit_event(event)
        except BaseException as write_exc:
            try:
                rechecked = lookup(event)
            except BaseException as lookup_exc:
                return "unresolved", lookup_exc
            if rechecked is None:
                return "confirmed_not_written", write_exc
            if _receipt_matches_event(rechecked, event, sink):
                return "confirmed_written", None
            return (
                "unresolved",
                AuditWormSinkError("WORM readback receipt differs from the unresolved audit event"),
            )
        if isinstance(receipt, AuditWormReceipt) and not _receipt_matches_event(
            receipt, event, sink
        ):
            return (
                "unresolved",
                AuditWormSinkError("WORM write receipt differs from the unresolved audit event"),
            )
        return "confirmed_written", None

    if not write_if_absent:
        if isinstance(sink, GcsWormEvidenceSink):
            from shared.audit.integrity import canonical_json
            from shared.audit.worm import audit_event_object_name

            if event.sequence is None:
                return (
                    "unresolved",
                    AuditWormSinkError("Unresolved GCS audit event is missing sequence"),
                )
            payload = event.to_dict()
            checksum = sha256_hex(payload)
            object_name = audit_event_object_name(event.event_id, event.sequence, checksum)
            prefix = getattr(sink, "_prefix", "")
            if prefix:
                object_name = f"{prefix}/{object_name}"
            try:
                existing = sink._recover_existing(
                    object_name=object_name,
                    record_type="audit-events",
                    record_id=event.event_id,
                    sequence=event.sequence,
                    checksum=checksum,
                    max_response_bytes=len(canonical_json(payload).encode("utf-8")) + 4096,
                    missing_ok=True,
                )
            except BaseException as exc:
                return "unresolved", exc
            if existing is None:
                return "confirmed_not_written", None
            if _receipt_matches_event(existing, event, sink):
                return "confirmed_written", None
            return (
                "unresolved",
                AuditWormSinkError("GCS WORM readback receipt differs from the unresolved audit event"),
            )
        return (
            "unresolved",
            AuditWormSinkError("WORM sink cannot prove absence without writing"),
        )

    # No lookup_audit_event (e.g. GcsWormEvidenceSink conditional write with 412 recovery):
    # retry the exact same event_id/sequence/event_hash. Never downgrade to absent on error.
    try:
        receipt = sink.write_audit_event(event)
    except BaseException as exc:
        return "unresolved", exc
    if isinstance(receipt, AuditWormReceipt) and not _receipt_matches_event(receipt, event, sink):
        return (
            "unresolved",
            AuditWormSinkError("WORM write receipt differs from the unresolved audit event"),
        )
    return "confirmed_written", None


@dataclass(frozen=True)
class AuditEvent:
    event_type: str
    actor: str
    action: str
    resource: str
    outcome: str
    correlation_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
    job_id: str | None = None
    event_id: str = field(default_factory=lambda: str(uuid4()))
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    sequence: int | None = None
    previous_hash: str | None = None
    event_hash: str | None = None
    signature_key_id: str = DEFAULT_AUDIT_INTEGRITY_KEY_ID
    signature_version: str = DEFAULT_AUDIT_SIGNATURE_VERSION
    signature_alg: str = DEFAULT_AUDIT_SIGNATURE_ALG
    worm_sink_id: str = DEFAULT_AUDIT_WORM_SINK_ID

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "actor": self.actor,
            "action": self.action,
            "resource": self.resource,
            "result": self.outcome,
            "outcome": self.outcome,
            "correlation_id": self.correlation_id,
            "job_id": self.job_id,
            "metadata": self.metadata,
            "occurred_at": self.occurred_at.isoformat(),
        }
        if self.event_hash is not None or self.sequence is not None:
            payload["integrity"] = {
                "sequence": self.sequence,
                "previous_hash": self.previous_hash,
                "event_hash": self.event_hash,
                "signature_key_id": self.signature_key_id,
                "signature_version": self.signature_version,
                "signature_alg": self.signature_alg,
                "worm_sink_id": self.worm_sink_id,
            }
        return payload


class InMemoryAuditLog:
    def __init__(self, *, worm_sink: AuditWormSink | None = None) -> None:
        self._events: list[AuditEvent] = []
        self._worm_sink = worm_sink
        # Serialises every chain read and append across threads (API requests
        # and in-process workers share one log), so a caller holding
        # ``commit_section`` owns the chain tail until it commits or aborts.
        self._lock = RLock()
        # Events recorded inside the active ``commit_section``. Only the lock
        # holder can observe a non-None value.
        self._staged: list[AuditEvent] | None = None
        # Integrity-stamped event(s) whose WORM write outcome could not be
        # confirmed written or confirmed absent. Held at the chain tail so
        # no subsequent append can reuse their sequence or fork the chain.
        self._unresolved: list[AuditEvent] = []

    def unresolved_events(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._unresolved)

    def record(self, event: AuditEvent) -> AuditEvent:
        with self._lock:
            if self._unresolved:
                raise AuditWormSinkError(
                    "Audit chain tail has an unresolved WORM event; wait for tail resolution"
                )
            previous_hash = (
                self._events[-1].event_hash if self._events else CHAIN_GENESIS_HASH
            )
            sink_id = _event_sink_id(event, self._worm_sink)
            attach_audit_event_integrity(
                event,
                sequence=len(self._events) + 1,
                previous_hash=previous_hash or CHAIN_GENESIS_HASH,
                sink_id=sink_id,
            )
            if self._staged is not None:
                self._staged.append(event)
            elif self._worm_sink is not None:
                self._worm_sink.write_audit_event(event)
            self._events.append(event)
            return event

    @contextmanager
    def commit_section(
        self,
        *,
        verify_before_commit: Callable[[], None] | None = None,
    ) -> Iterator[None]:
        """Hold the chain across a caller's commit; reconcile or roll back on sink failure.

        This process-local log has no SQL transaction. A caller whose audit
        must be indivisible from another in-process commit (for example a job's
        terminal transition) records inside this section. Every other thread's
        ``record``/``list_events`` waits, so the events recorded here stay the
        chain tail until the body ends. If the body raises they are removed
        and never reach the WORM sink; if it completes and a WORM sink is
        configured, each staged event is written to the sink and its outcome is
        classified using the sink's own exact readback/recovery:

        - confirmed written (normal return, local ``lookup_audit_event`` match,
          or GCS conditional-write 412 exact recovery): if
          ``verify_before_commit`` passes, the event stays in the chain with its
          exact ``event_id``, ``sequence``, and ``event_hash``; if
          ``verify_before_commit`` rejects (e.g. lease expired during WORM I/O),
          publication in ``_events`` is withheld and the already-persisted event
          is reserved in ``_unresolved`` so a fresh lease can recover the exact
          immutable object;
        - confirmed not written (local ``lookup_audit_event`` returns ``None``,
          or GCS rejects pre-create): the unwritten event is removed from the
          chain and the sink error propagates so the enclosing boundary rolls
          back cleanly;
        - unresolved (readback/recovery fails or sink cannot prove absence):
          the event is not published in ``_events`` yet, nor discarded; it is
          reserved in ``_unresolved`` with its exact ``event_id``, ``sequence``,
          and ``event_hash`` and :class:`AuditWormWriteUnresolvedError` is
          raised so the caller withholds success and recovers the same event on
          retry.
        """
        with self._lock:
            if self._staged is not None:
                raise RuntimeError("audit commit sections do not nest")
            if self._unresolved:
                raise AuditWormSinkError(
                    "Audit chain tail has an unresolved WORM event; wait for tail resolution"
                )
            start = len(self._events)
            staged: list[AuditEvent] = []
            self._staged = staged
            try:
                yield
            except BaseException:
                del self._events[start:]
                raise
            finally:
                self._staged = None
            if self._worm_sink is not None:
                written = 0
                for event in staged:
                    outcome, error = _write_or_classify_staged_event(
                        self._worm_sink, event
                    )
                    if outcome == "confirmed_written":
                        written += 1
                        continue
                    del self._events[start + written :]
                    if outcome == "confirmed_not_written":
                        assert error is not None
                        raise error
                    self._unresolved = [event]
                    raise AuditWormWriteUnresolvedError(
                        f"WORM write outcome is unresolved for audit event {event.event_id}: {error}",
                        events=(event,),
                    ) from error
            if verify_before_commit is not None:
                try:
                    verify_before_commit()
                except BaseException:
                    del self._events[start:]
                    if self._worm_sink is not None and staged:
                        self._unresolved = list(staged)
                    raise

    @contextmanager
    def resolve_unresolved_section(
        self,
        expected_events: Iterable[AuditEvent],
        *,
        write_if_absent: bool = True,
    ) -> Iterator[str]:
        """Resolve reserved unresolved WORM tail event(s) and commit them atomically.

        Yields ``"confirmed_written"`` when every expected event is confirmed
        present in the WORM sink (or when no sink is configured), or
        ``"confirmed_not_written"`` when ``write_if_absent=False`` and exact
        readback proves every expected event was never written. Publication to
        ``_events`` and clearing ``_unresolved`` only happen if the caller's
        body completes without raising (for example after post-I/O lease
        verification passes).
        """
        expected = tuple(expected_events)
        with self._lock:
            if self._staged is not None:
                raise RuntimeError("audit commit sections do not nest")
            if not expected or tuple(self._unresolved) != expected:
                raise AuditWormWriteUnresolvedError(
                    "Unresolved audit tail does not match pending commit events",
                    events=tuple(self._unresolved),
                )
            outcomes: list[str] = []
            if self._worm_sink is not None:
                for event in expected:
                    outcome, error = _resolve_unresolved_event(
                        self._worm_sink,
                        event,
                        write_if_absent=write_if_absent,
                    )
                    if outcome == "confirmed_written":
                        outcomes.append(outcome)
                        continue
                    if outcome == "confirmed_not_written":
                        if not write_if_absent:
                            outcomes.append(outcome)
                            continue
                        self._unresolved = []
                        assert error is not None
                        raise error
                    raise AuditWormWriteUnresolvedError(
                        f"WORM write outcome remains unresolved for audit event {event.event_id}: {error}",
                        events=tuple(self._unresolved),
                    ) from error
            if not outcomes or all(o == "confirmed_written" for o in outcomes):
                resolved_outcome = "confirmed_written"
            elif not write_if_absent and all(o == "confirmed_not_written" for o in outcomes):
                resolved_outcome = "confirmed_not_written"
            else:
                raise AuditWormWriteUnresolvedError(
                    "Mixed WORM readback outcomes across unresolved audit events",
                    events=tuple(self._unresolved),
                )
            yield resolved_outcome
            if resolved_outcome == "confirmed_written":
                self._events.extend(expected)
            self._unresolved = []

    def list_events(
        self,
        *,
        correlation_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[AuditEvent]:
        with self._lock:
            events = list(self._events)
        if tenant_id is not None:
            events = [
                event
                for event in events
                if str(event.metadata.get("tenant_id") or "") == tenant_id
            ]
        if correlation_id is not None:
            events = [
                event for event in events if event.correlation_id == correlation_id
            ]
        return events

    def verify_chain(self) -> AuditChainVerification:
        with self._lock:
            return verify_audit_chain(list(self._events))

    def replay(self, events: Iterable[AuditEvent]) -> list[AuditEvent]:
        """Append restored events in their original chain order.

        Replaying into an empty sink preserves the original sequence numbers,
        hashes, actor, correlation id, and WORM metadata because the integrity
        payload is deterministic for a given ordered event stream.
        """

        replayed: list[AuditEvent] = []
        with self._lock:
            for event in sorted(events, key=_audit_event_replay_key):
                replayed.append(self.record(event))
        return replayed

    def append_verbatim(self, event: AuditEvent) -> AuditEvent:
        """Append an already-stamped event without re-stamping or re-writing WORM.

        Restore paths rehydrate events that were integrity-stamped and written
        to the immutable sink when they were first recorded. Re-``record()``ing
        them would renumber the chain and re-write the same WORM object, which
        the append-only sinks reject by design, so the persisted
        ``sequence``/``previous_hash``/``event_hash`` are kept verbatim.

        Chain contiguity is deliberately *not* enforced here: a document whose
        events were deleted or reordered must rehydrate and then fail
        :meth:`verify_chain`, which is what makes the tampering visible. Raising
        at append time would instead hide it behind a load error.
        """

        if event.sequence is None or event.event_hash is None:
            raise ValueError(
                "append_verbatim requires an already-stamped event; "
                "use record() for new events"
            )
        with self._lock:
            self._events.append(event)
        return event

    def delete_event(self, event_id: str) -> None:
        raise AuditImmutabilityError(
            f"audit sink is append-only; delete denied for {event_id}"
        )

    def update_event_metadata(self, event_id: str, metadata: dict[str, Any]) -> None:
        raise AuditImmutabilityError(
            f"audit sink is append-only; update denied for {event_id}"
        )


def _audit_event_replay_key(event: AuditEvent) -> tuple[int, str, str]:
    return (
        event.sequence if event.sequence is not None else 2**63 - 1,
        event.occurred_at.isoformat(),
        event.event_id,
    )


def _event_sink_id(event: AuditEvent, worm_sink: AuditWormSink | None) -> str:
    if event.event_hash is not None:
        return event.worm_sink_id
    if worm_sink is not None:
        return worm_sink.sink_id
    return event.worm_sink_id
