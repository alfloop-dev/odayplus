"""Durable external-data ingestion run history (ODP-FLOW-001).

Durable twin of
:class:`modules.external_data.application.ingestion_store.InMemoryIngestionRunStore`.
Records live in the generic ``durable_documents`` table through
:class:`SqliteDocumentStore`. odayplus no longer performs external ingestion, so
this serves the runs persisted before the retirement.

``group_key`` is the provider id, so ``latest_per_provider`` resolves to the
newest run per provider with a single grouped query.
"""

from __future__ import annotations

from typing import Any

from modules.external_data.application.ingestion_store import IngestionRunRecord
from modules.external_data.workers.scheduled_fetch import SourceFreshnessEvidence
from shared.infrastructure.persistence.document_store import SqliteDocumentStore


class DurableIngestionRunStore:
    """Durable mirror of ``InMemoryIngestionRunStore``."""

    _C = "external_data.ingestion_runs"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")


    def save(self, record: IngestionRunRecord) -> IngestionRunRecord:
        # Runs are write-once (a fresh run_id per accepted ingestion); an
        # existing run_id upserts in place and keeps its version/ordinal.
        if self._store.get(self._C, record.run_id) is None:
            self._store.append_version(
                self._C,
                record.run_id,
                record,
                group_key=record.provider_id,
                correlation_id=record.correlation_id,
            )
        else:
            self._store.put(
                self._C,
                record.run_id,
                record,
                group_key=record.provider_id,
                correlation_id=record.correlation_id,
            )
        return record

    def get(self, run_id: str) -> IngestionRunRecord | None:
        return self._store.get(self._C, run_id)

    def list_runs(
        self, *, provider_id: str | None = None, limit: int | None = None
    ) -> list[IngestionRunRecord]:
        options = {} if limit is None else {"limit": limit}
        if provider_id is not None:
            return self._store.list_by_group(self._C, provider_id, **options)
        return self._store.list_all(self._C, **options)

    def latest_per_provider(self) -> list[IngestionRunRecord]:
        return self._store.latest_per_group(self._C)

    def freshness(self) -> list[SourceFreshnessEvidence]:
        return [record.freshness for record in self.latest_per_provider()]

    def quarantine_records(
        self, *, provider_id: str | None = None
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for record in self.list_runs(provider_id=provider_id):
            for item in record.quarantine:
                payload = item.to_dict()
                payload["run_id"] = record.run_id
                payload["provider_id"] = record.provider_id
                rows.append(payload)
        return rows


__all__ = ["DurableIngestionRunStore"]
