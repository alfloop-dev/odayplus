"""Durable, restart-survivable product-shell store (ODP-PGAP-SHELL-001).

Durable implementation of
:class:`modules.opsboard.application.shell.ShellRepository`, backed by
:class:`SqliteDocumentStore` (the same generic ``durable_documents`` table the
other durable repositories use). Task assignments, notification inbox state and
preferences, role/workspace administration grants, settings, and franchisee
acknowledgements and reports all survive a process restart, as does the
idempotency replay cache that keeps a retried write from double-applying.

The service depends on the typed contract rather than the document store, so
collection naming and blob layout stay an infrastructure detail.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

from modules.opsboard.application.operator_live_repository import OperatorLiveRepositoryError
from modules.opsboard.application.shell import (
    FRANCHISEE_REPORT_ATTACHMENTS,
    SHELL_COLLECTIONS,
    ShellIdempotencyRecord,
)
from shared.audit.durable_delivery import DurableAuditDelivery
from shared.audit.events import AuditEvent
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.job_queue import DurableJobQueue


def _attachment_doc_id(report_id: str, attachment_id: str) -> str:
    if (
        not report_id
        or not attachment_id
        or "/" in report_id
        or "/" in attachment_id
        or "\\" in report_id
        or "\\" in attachment_id
    ):
        raise ValueError("invalid report attachment identifier")
    return f"{report_id}/{attachment_id}"


class DurableShellRepository:
    """Durable mirror of ``InMemoryShellRepository``."""

    _IDEMPOTENCY = "operator.shell_idempotency"

    def __init__(
        self,
        store: SqliteDocumentStore,
        *,
        audit_log: Any | None = None,
        job_queue: Any | None = None,
    ) -> None:
        self._store = store
        self._audit_log = audit_log
        self._job_queue = job_queue

    @property
    def tenant_id(self) -> str | None:
        return getattr(self._store, "tenant_id", None)

    def _platform_audit(self) -> DurableAuditLog:
        """Return the platform audit log that shares this store's SQL engine."""
        engine = self._store.engine
        if self._audit_log is None:
            self._audit_log = DurableAuditLog(engine)
        audit_log = self._audit_log
        if not isinstance(audit_log, DurableAuditLog) or audit_log._engine is not engine:
            raise OperatorLiveRepositoryError(
                "franchisee reports require the platform audit log on the same database engine"
            )
        if audit_log._worm_sink is not None:
            if self._job_queue is None:
                # Older router callers share the SQL queue table; production
                # supplies the worker's same-engine queue instance.
                self._job_queue = DurableJobQueue(engine)
            if getattr(self._job_queue, "_engine", None) is not engine:
                raise OperatorLiveRepositoryError(
                    "franchisee reports require a same-engine queue for audit delivery"
                )
        return audit_log

    def list_records(self, collection: str) -> list[dict[str, Any]]:
        return self._store.list_all(collection)

    def save_record(self, collection: str, doc_id: str, record: dict[str, Any]) -> None:
        self._store.put(collection, doc_id, record)

    def create_record(self, collection: str, doc_id: str, record: dict[str, Any]) -> bool:
        return self._store.put_if_absent(collection, doc_id, record)

    def save_attachment(
        self,
        report_id: str,
        attachment_id: str,
        record: dict[str, Any],
    ) -> bool:
        return self._store.put_if_absent(
            FRANCHISEE_REPORT_ATTACHMENTS,
            _attachment_doc_id(report_id, attachment_id),
            record,
        )

    def get_attachment(self, report_id: str, attachment_id: str) -> dict[str, Any] | None:
        return self._store.get(
            FRANCHISEE_REPORT_ATTACHMENTS,
            _attachment_doc_id(report_id, attachment_id),
        )

    @contextmanager
    def report_transaction(self, *, lock_key: str) -> Iterator[None]:
        engine = getattr(self._store, "engine", None)
        if engine is None or not callable(getattr(engine, "transaction", None)):
            raise OperatorLiveRepositoryError(
                "durable shell report transaction requires a database engine"
            )
        tenant_scope = self.tenant_id or "default"
        self._platform_audit()
        advisory_key = f"operator.shell_franchisee_report:{tenant_scope}:{lock_key}"
        with engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                engine.query_one(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                    (advisory_key,),
                )
            elif hasattr(engine, "_conn") and not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def record_platform_audit(self, event: AuditEvent) -> AuditEvent:
        """Append ``event`` in the caller's transaction, WORM intent included."""
        audit_log = self._platform_audit()
        tenant_id = str(event.metadata.get("tenant_id") or "")
        if not tenant_id or (self.tenant_id is not None and self.tenant_id != tenant_id):
            raise OperatorLiveRepositoryError(
                "franchisee report audit tenant differs from the shell store tenant"
            )
        with ExitStack() as stack:
            if audit_log._worm_sink is not None:
                stack.enter_context(
                    audit_log.transactional_worm_sink(
                        DurableAuditDelivery(
                            self._store.engine, tenant_id, self._job_queue, audit_log._worm_sink
                        )
                    )
                )
            return audit_log.record(event)

    def list_idempotency_records(self) -> list[ShellIdempotencyRecord]:
        return self._store.list_all(self._IDEMPOTENCY)

    def get_idempotency_record(
        self,
        action: str,
        actor_subject_id: str | None,
        key: str,
    ) -> ShellIdempotencyRecord | None:
        return self._store.get(self._IDEMPOTENCY, f"{action}:{actor_subject_id}:{key}")

    def save_idempotency_record(self, record: ShellIdempotencyRecord) -> None:
        self._store.put(self._IDEMPOTENCY, f"{record.action}:{record.actor_subject_id}:{record.key}", record)

    def clear(self) -> None:
        for collection in (*SHELL_COLLECTIONS, self._IDEMPOTENCY):
            self._store.delete_collection(collection)


__all__ = ["DurableShellRepository"]
