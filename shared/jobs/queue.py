from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import Any
from uuid import uuid4

NON_EXECUTABLE_RECEIPT_JOB_TYPE_SUFFIXES = (
    ".receipt",
    ".command-receipt",
)

AUDIT_DELIVERY_JOB_TYPES = ("canonical-audit-delivery", "store-ops-audit-delivery", "durable-audit-delivery", "retained-evidence-delivery")


def is_non_executable_receipt_job_type(job_type: str) -> bool:
    """Return whether a durable queue row is evidence rather than worker work."""

    return job_type.endswith(NON_EXECUTABLE_RECEIPT_JOB_TYPE_SUFFIXES)


from shared.governance.vocabularies import JobDeliveryState, JobStatus

# Business outcomes that also settle delivery: once the work itself has reached
# one of these, no further delivery attempt is owed, so a leftover
# ``JobDeliveryState.RETRYING`` from an earlier attempt would misreport the job
# as still being redelivered (ODP-FR-SHARED-001 orthogonality rule).
#
# ``JobStatus.FAILED`` is deliberately excluded: a failure that exhausted its
# retry budget carries ``JobDeliveryState.DEAD_LETTER``, which is delivery
# information the caller still needs. ``QUEUED`` and ``RUNNING`` are excluded
# because delivery is still in flight there.
DELIVERY_SETTLED_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.SUCCEEDED, JobStatus.PARTIAL, JobStatus.CANCELLED}
)


class NonRetryableJobError(RuntimeError):
    """Raised when a job should fail permanently without further retries."""

    pass


class JobFenceRejectedError(ValueError):
    """Raised when a job status update or heartbeat is rejected due to version or fence token mismatch."""

    pass


JOB_FEATURE_FLAG_MAP: dict[str, str] = {
    "priceops.execute": "high_risk.priceops.execute",
    "priceops_job": "high_risk.priceops.execute",
    "adlift.approve": "high_risk.adlift.approve",
    "adlift_job": "high_risk.adlift.approve",
    "netplan.approve": "high_risk.netplan.approve",
    "netplan_job": "high_risk.netplan.approve",
    "model.publish": "high_risk.model.publish",
    "model_publish_job": "high_risk.model.publish",
    "sitescore.approve": "high_risk.sitescore.approve",
    "sitescore_job": "high_risk.sitescore.approve",
}


def resolve_job_feature_flag_key(job_type: str, payload: dict[str, Any] | None = None) -> str | None:
    """Resolve the feature flag key for a given job type or payload."""

    canonical = JOB_FEATURE_FLAG_MAP.get(job_type)
    if canonical is not None:
        return canonical
    if payload and "feature_flag" in payload:
        return str(payload["feature_flag"])
    return None


def check_job_feature_flag(
    job_type: str, payload: dict[str, Any] | None = None, *, flags: Any = None, on: Any = None
) -> None:
    """Enforce feature flag check for job execution per FR-SHARED-004.

    If the mapped feature flag is disabled, raises NonRetryableJobError.
    """

    flag_key = resolve_job_feature_flag_key(job_type, payload)
    if flag_key:
        from shared.auth.feature_flags import default_registry

        reg = flags or default_registry()
        if not reg.is_enabled(flag_key, on=on):
            raise NonRetryableJobError(
                f"Feature flag {flag_key!r} is disabled (kill-switch engaged). "
                f"Job execution for {job_type!r} refused."
            )



@dataclass(frozen=True)
class JobRequest:
    job_type: str
    payload: dict[str, Any]
    idempotency_key: str | None = None
    # Internal reservation identity for transaction-owned workflow jobs.
    job_id: str | None = None


@dataclass(frozen=True)
class JobRecord:
    job_type: str
    payload: dict[str, Any]
    correlation_id: str
    idempotency_key: str | None = None
    status: JobStatus = JobStatus.QUEUED
    delivery_state: JobDeliveryState | None = None
    job_id: str = field(default_factory=lambda: str(uuid4()))
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    attempts: int = 0
    leased_until: datetime | None = None
    max_retries: int = 3
    fence_token: int = 0
    version: int = 1
    locked_by: str | None = None
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "status": self.status.value,
            "delivery_state": self.delivery_state.value if self.delivery_state else None,
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "payload": self.payload,
            "created_at": self.created_at.isoformat(),
            "attempts": self.attempts,
            "leased_until": self.leased_until.isoformat() if self.leased_until else None,
            "max_retries": self.max_retries,
            "fence_token": self.fence_token,
            "version": self.version,
            "locked_by": self.locked_by,
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "lease_expires_at": self.lease_expires_at.isoformat()
            if self.lease_expires_at
            else None,
            "error_message": self.error_message,
        }


class _InMemoryQueueCommitScope:
    """Per-section rollback handle for :meth:`InMemoryJobQueue.commit_section`."""

    def __init__(
        self,
        jobs: dict[str, JobRecord],
        pending_commits: dict[str, dict[str, Any]],
    ) -> None:
        self._jobs = jobs
        self._pending_commits = pending_commits
        self._checkpoints: dict[str, tuple[bool, JobRecord | None]] = {}

    def checkpoint(self, job_id: str) -> None:
        if job_id not in self._checkpoints:
            if job_id in self._jobs:
                self._checkpoints[job_id] = (True, self._jobs[job_id])
            else:
                self._checkpoints[job_id] = (False, None)

    def save_pending_commit(self, job_id: str, state: dict[str, Any]) -> None:
        self._pending_commits[job_id] = state

    def clear_pending_commit(self, job_id: str) -> None:
        self._pending_commits.pop(job_id, None)

    def _rollback(self) -> None:
        for job_id, (existed, record) in self._checkpoints.items():
            if existed and record is not None:
                self._jobs[job_id] = record
            else:
                self._jobs.pop(job_id, None)


class InMemoryJobQueue:
    def __init__(self, *, flags: Any = None) -> None:
        self._flags = flags
        self._jobs: dict[str, JobRecord] = {}
        self._idempotency_index: dict[str, str] = {}
        self._pending_commits: dict[str, dict[str, Any]] = {}
        self._reservation_lock = RLock()

    def get_pending_commit(self, job_id: str) -> dict[str, Any] | None:
        with self._reservation_lock:
            return self._pending_commits.get(job_id)

    def count_active_jobs(self, *, tenant_id: str | None = None) -> int:
        with self._reservation_lock:
            return sum(
                1
                for job in self._jobs.values()
                if job.status in (JobStatus.QUEUED, JobStatus.RUNNING)
                and not is_non_executable_receipt_job_type(job.job_type)
                and (tenant_id is None or str(job.payload.get("tenant_id") or "") == tenant_id)
            )

    def enqueue(self, request: JobRequest, *, correlation_id: str) -> tuple[JobRecord, bool]:
        with self._reservation_lock:
            # Enforce kill-switch / feature flag check at enqueue time
            check_job_feature_flag(request.job_type, request.payload, flags=self._flags)

            if request.idempotency_key:
                existing_job_id = self._idempotency_index.get(request.idempotency_key)
                if existing_job_id is not None:
                    return self._jobs[existing_job_id], False

            record = JobRecord(
                job_type=request.job_type,
                payload=request.payload,
                correlation_id=correlation_id,
                idempotency_key=request.idempotency_key,
                **({"job_id": request.job_id} if request.job_id else {}),
            )
            if record.job_id in self._jobs:
                raise ValueError("Job identity is already reserved")
            self._jobs[record.job_id] = record
            if request.idempotency_key:
                self._idempotency_index[request.idempotency_key] = record.job_id
            return record, True

    @contextmanager
    def commit_section(self) -> Iterator[_InMemoryQueueCommitScope]:
        """Hold this queue's state lock across a caller's dependent writes.

        The in-memory queue has no SQL transaction. A handler whose process-local
        side effects (for example an audit record and configured WORM write) must
        be indivisible from its terminal transition holds this so a concurrent
        cancel, reclaim or another job's completion cannot interleave between
        them. Any job checkpointed via ``scope.checkpoint(job_id)`` is restored
        if the section aborts before committing, so no other thread can observe
        an uncommitted terminal transition. Reentrant for the holding thread;
        every queue method takes the same lock.
        """
        with self._reservation_lock:
            scope = _InMemoryQueueCommitScope(self._jobs, self._pending_commits)
            try:
                yield scope
            except BaseException:
                scope._rollback()
                raise

    def get(self, job_id: str) -> JobRecord | None:
        with self._reservation_lock:
            return self._jobs.get(job_id)

    def lease(self, lease_duration_seconds: float) -> JobRecord | None:
        import dataclasses
        from datetime import timedelta

        with self._reservation_lock:
            now = datetime.now(UTC)

            # Sort by creation time to act as a FIFO queue
            for record in sorted(
                self._jobs.values(),
                key=lambda r: (r.job_type not in AUDIT_DELIVERY_JOB_TYPES, r.created_at, r.job_id),
            ):
                if is_non_executable_receipt_job_type(record.job_type):
                    continue
                is_eligible = record.status == JobStatus.QUEUED or (
                    record.status == JobStatus.RUNNING
                    and record.leased_until is not None
                    and record.leased_until < now
                )
                if is_eligible:
                    try:
                        check_job_feature_flag(record.job_type, record.payload, flags=self._flags)
                    except NonRetryableJobError as exc:
                        new_record = dataclasses.replace(
                            record,
                            status=JobStatus.FAILED,
                            leased_until=None,
                            error_message=str(exc),
                        )
                        self._jobs[record.job_id] = new_record
                        continue

                    if record.attempts >= record.max_retries:

                        # Move to DLQ (failed status)
                        new_record = dataclasses.replace(
                            record,
                            status=JobStatus.FAILED,
                            delivery_state=JobDeliveryState.DEAD_LETTER,
                            leased_until=None,
                        )
                        self._jobs[record.job_id] = new_record
                        continue

                    leased_until = now + timedelta(seconds=lease_duration_seconds)
                    new_record = dataclasses.replace(
                        record,
                        status=JobStatus.RUNNING,
                        delivery_state=record.delivery_state,
                        attempts=record.attempts + 1,
                        leased_until=leased_until,
                    )
                    self._jobs[record.job_id] = new_record
                    return new_record
            return None

    def complete(self, job_id: str, lease_token: datetime | str | None = None) -> bool:
        import dataclasses

        with self._reservation_lock:
            if job_id in self._jobs:
                record = self._jobs[job_id]
                if lease_token is not None:
                    token_str = (
                        lease_token.isoformat()
                        if isinstance(lease_token, datetime)
                        else str(lease_token)
                    )
                    current_token_str = (
                        record.leased_until.isoformat() if record.leased_until else None
                    )
                    if record.status != JobStatus.RUNNING or current_token_str != token_str:
                        return False
                self._jobs[job_id] = dataclasses.replace(
                    record, status=JobStatus.SUCCEEDED, delivery_state=None, leased_until=None
                )
                return True
            return False

    def fail(self, job_id: str, lease_token: datetime | str | None = None) -> bool:
        import dataclasses

        with self._reservation_lock:
            if job_id in self._jobs:
                record = self._jobs[job_id]
                if lease_token is not None:
                    token_str = (
                        lease_token.isoformat()
                        if isinstance(lease_token, datetime)
                        else str(lease_token)
                    )
                    current_token_str = (
                        record.leased_until.isoformat() if record.leased_until else None
                    )
                    if record.status != JobStatus.RUNNING or current_token_str != token_str:
                        return False
                if record.attempts < record.max_retries:
                    self._jobs[job_id] = dataclasses.replace(
                        record,
                        status=JobStatus.QUEUED,
                        delivery_state=JobDeliveryState.RETRYING,
                        leased_until=None,
                    )
                else:
                    self._jobs[job_id] = dataclasses.replace(
                        record,
                        status=JobStatus.FAILED,
                        delivery_state=JobDeliveryState.DEAD_LETTER,
                        leased_until=None,
                    )
                return True
            return False

    def get_by_idempotency_key(self, idempotency_key: str) -> JobRecord | None:
        with self._reservation_lock:
            job_id = self._idempotency_index.get(idempotency_key)
            return self.get(job_id) if job_id else None

    def replay(
        self, job_id: str, *, expected_version: int | None = None, fence_token: int | None = None
    ) -> JobRecord:
        with self._reservation_lock:
            if job_id not in self._jobs:
                raise ValueError(f"Job {job_id} not found")
            record = self._jobs[job_id]
            if expected_version is not None and record.version != expected_version:
                raise ValueError("Fence/version mismatch")
            if fence_token is not None and record.fence_token != fence_token:
                raise ValueError("Fence/version mismatch")

            payload = dict(record.payload)
            payload.pop("_retry_count", None)
            payload.pop("stage_attempts", None)
            payload.pop("current_stage", None)

            updated = JobRecord(
                job_type=record.job_type,
                payload=payload,
                correlation_id=record.correlation_id,
                idempotency_key=record.idempotency_key,
                status=JobStatus.QUEUED,
                delivery_state=None,
                job_id=record.job_id,
                created_at=record.created_at,
                fence_token=record.fence_token,
                version=record.version + 1,
                locked_by=None,
                heartbeat_at=None,
                lease_expires_at=None,
                attempts=0,
                error_message=None,
            )
            self._jobs[job_id] = updated
            if job_id in self._pending_commits:
                self._pending_commits[job_id] = {
                    **self._pending_commits[job_id],
                    "cancel_requested": False,
                }
            return updated

    def claim_next(self, worker_id: str = "worker-1", *, audit_only: bool = False) -> JobRecord | None:
        with self._reservation_lock:
            now = datetime.now(UTC)
            for record in sorted(
                self._jobs.values(),
                key=lambda r: (
                    r.job_id not in self._pending_commits,
                    r.job_type not in AUDIT_DELIVERY_JOB_TYPES,
                    r.created_at,
                    r.job_id,
                ),
            ):
                job_id = record.job_id
                has_pending_commit = job_id in self._pending_commits
                is_eligible = (
                    record.status == JobStatus.QUEUED
                    or (record.status == JobStatus.CANCELLED and has_pending_commit)
                    or (
                        record.status == JobStatus.RUNNING
                        and record.lease_expires_at is not None
                        and record.lease_expires_at < now
                    )
                )
                if (
                    is_eligible
                    and not is_non_executable_receipt_job_type(record.job_type)
                    and (not audit_only or record.job_type in AUDIT_DELIVERY_JOB_TYPES)
                ):
                    try:
                        check_job_feature_flag(record.job_type, record.payload, flags=self._flags)
                    except NonRetryableJobError as exc:
                        from dataclasses import replace
                        self._jobs[job_id] = replace(
                            record, status=JobStatus.FAILED,
                            delivery_state=JobDeliveryState.DEAD_LETTER,
                            version=record.version + 1, error_message=str(exc),
                        )
                        continue
                    updated = JobRecord(
                        job_type=record.job_type,
                        payload=record.payload,
                        correlation_id=record.correlation_id,
                        idempotency_key=record.idempotency_key,
                        status=JobStatus.RUNNING,
                        delivery_state=record.delivery_state,
                        job_id=record.job_id,
                        created_at=record.created_at,
                        fence_token=record.fence_token + 1,
                        version=record.version + 1,
                        locked_by=worker_id,
                        heartbeat_at=now,
                        lease_expires_at=now + timedelta(seconds=45),
                        attempts=record.attempts + 1,
                    )
                    self._jobs[job_id] = updated
                    return updated
        return None

    def update_status(
        self,
        job_id: str,
        status: JobStatus,
        payload: dict[str, Any] | None = None,
        *,
        delivery_state: JobDeliveryState | None = None,
        expected_version: int | None = None,
        fence_token: int | None = None,
        expected_status: JobStatus | None = None,
        error_message: str | None = None,
    ) -> None:
        """Write a job's outcome, and settle its delivery state alongside it.

        ``delivery_state`` keeps its existing three-way meaning for callers:

        - omitted / ``None`` on a non-settled status (``QUEUED``, ``RUNNING``,
          ``FAILED``) leaves the stored delivery state untouched;
        - an explicit value writes that value, so the worker's
          ``FAILED`` + ``DEAD_LETTER`` and ``QUEUED`` + ``RETRYING`` writes in
          ``apps/worker/oday_worker/main.py`` are unchanged;
        - any status in :data:`DELIVERY_SETTLED_JOB_STATUSES` clears it to
          ``None``, because the work is finished and no delivery attempt is
          still owed.

        The settled-status rule wins over an explicit ``delivery_state``. That
        is the pre-existing behaviour for ``SUCCEEDED``, now extended to
        ``PARTIAL`` and ``CANCELLED``; no call site has to change and no
        signature changes.
        """

        with self._reservation_lock:
            if job_id not in self._jobs:
                raise ValueError(f"Job {job_id} not found")
            record = self._jobs[job_id]
            if expected_version is not None and record.version != expected_version:
                raise JobFenceRejectedError(
                    f"Job version mismatch: expected {expected_version}, got {record.version}"
                )
            if fence_token is not None and record.fence_token != fence_token:
                raise JobFenceRejectedError(
                    f"Job fence token mismatch: expected {fence_token}, got {record.fence_token}"
                )
            if expected_status is not None and record.status != expected_status:
                raise JobFenceRejectedError(
                    f"Job status mismatch: expected {expected_status.value}, got {record.status.value}"
                )

            resolved_payload = payload if payload is not None else record.payload
            resolved_status = status
            if status == JobStatus.CANCELLED and isinstance(resolved_payload, dict):
                from shared.jobs.receipts import settle_cancelled_batch_receipt

                resolved_payload = settle_cancelled_batch_receipt(
                    resolved_payload,
                    job_id=record.job_id,
                    job_type=record.job_type,
                    tenant_id=resolved_payload.get("tenant_id"),
                    correlation_id=record.correlation_id,
                    idempotency_key=record.idempotency_key,
                    created_at=record.created_at.isoformat() if hasattr(record.created_at, "isoformat") else str(record.created_at),
                )
                if isinstance(resolved_payload, dict) and "receipt" in resolved_payload:
                    receipt_status = resolved_payload["receipt"].get("status")
                    if receipt_status:
                        resolved_status = JobStatus(receipt_status.lower())

            resolved_delivery = delivery_state if delivery_state is not None else record.delivery_state
            if resolved_status in DELIVERY_SETTLED_JOB_STATUSES:
                # Parity with DurableJobQueue.update_status: a settled outcome
                # clears delivery mechanics rather than inheriting the previous
                # record's RETRYING.
                resolved_delivery = None

            if status == JobStatus.CANCELLED and job_id in self._pending_commits:
                self._pending_commits[job_id] = {
                    **self._pending_commits[job_id],
                    "cancel_requested": True,
                }

            self._jobs[job_id] = JobRecord(
                job_type=record.job_type,
                payload=resolved_payload,
                correlation_id=record.correlation_id,
                idempotency_key=record.idempotency_key,
                status=resolved_status,
                delivery_state=resolved_delivery,
                job_id=record.job_id,
                created_at=record.created_at,
                fence_token=record.fence_token,
                version=record.version + 1,
                locked_by=record.locked_by if resolved_status == JobStatus.RUNNING else None,
                heartbeat_at=record.heartbeat_at if resolved_status == JobStatus.RUNNING else None,
                lease_expires_at=record.lease_expires_at if resolved_status == JobStatus.RUNNING else None,
                attempts=record.attempts,
                error_message=error_message or record.error_message,
            )

    def heartbeat(self, job_id: str, expected_version: int, fence_token: int) -> int:
        with self._reservation_lock:
            if job_id not in self._jobs:
                raise ValueError(f"Job {job_id} not found")
            record = self._jobs[job_id]
            if (
                record.status != JobStatus.RUNNING
                or record.version != expected_version
                or record.fence_token != fence_token
            ):
                raise JobFenceRejectedError("Fence/version mismatch")
            new_version = expected_version + 1
            self._jobs[job_id] = JobRecord(
                job_type=record.job_type,
                payload=record.payload,
                correlation_id=record.correlation_id,
                idempotency_key=record.idempotency_key,
                status=record.status,
                delivery_state=record.delivery_state,
                job_id=record.job_id,
                created_at=record.created_at,
                fence_token=record.fence_token,
                version=new_version,
                locked_by=record.locked_by,
                heartbeat_at=datetime.now(UTC),
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=45),
                attempts=record.attempts,
                error_message=record.error_message,
            )
            return new_version


__all__ = [
    "DELIVERY_SETTLED_JOB_STATUSES",
    "InMemoryJobQueue",
    "JobDeliveryState",
    "JobFenceRejectedError",
    "JobRecord",
    "JobRequest",
    "JobStatus",
    "NonRetryableJobError",
    "check_job_feature_flag",
    "is_non_executable_receipt_job_type",
    "resolve_job_feature_flag_key",
]
