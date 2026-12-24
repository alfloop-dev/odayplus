"""Queryable history of the external-data ingestion runs odayplus performed.

odayplus no longer fetches external sources, so nothing in the product writes a
new :class:`IngestionRunRecord`. The records persisted before the retirement
stay queryable: the API (``/external-data/ingestion-runs`` and ``/quarantine``)
and the Operator Console read them through :class:`InMemoryIngestionRunStore` or
its durable twin in ``shared.infrastructure.persistence.external_data``, which
mirrors this read surface.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from modules.external_data.workers.scheduled_fetch import SourceFreshnessEvidence


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True)
class QuarantineRecord:
    """One DQ-quarantined source record, with its reasons preserved."""

    source_system: str
    source_record_id: str
    canonical_target: str
    quarantine_reasons: tuple[str, ...]
    issues: tuple[dict[str, str | None], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_system": self.source_system,
            "source_record_id": self.source_record_id,
            "canonical_target": self.canonical_target,
            "quarantine_reasons": list(self.quarantine_reasons),
            "issues": [dict(issue) for issue in self.issues],
        }


@dataclass(frozen=True)
class LineageRecord:
    """Provenance envelope for one landed source record (ODP-DATA-07 §2)."""

    contract_id: str
    source_system: str
    source_id: str
    source_record_id: str
    canonical_target: str
    mapping_id: str
    schema_version: str
    accepted: bool
    event_time: datetime | None
    observation_time: datetime | None
    ingestion_time: datetime
    quarantine_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "source_system": self.source_system,
            "source_id": self.source_id,
            "source_record_id": self.source_record_id,
            "canonical_target": self.canonical_target,
            "mapping_id": self.mapping_id,
            "schema_version": self.schema_version,
            "accepted": self.accepted,
            "event_time": _iso(self.event_time),
            "observation_time": _iso(self.observation_time),
            "ingestion_time": _iso(self.ingestion_time),
            "quarantine_reasons": list(self.quarantine_reasons),
        }


@dataclass(frozen=True)
class IngestionRunRecord:
    """A single persisted, queryable ingestion run (canonical output + lineage)."""

    run_id: str
    provider_id: str
    schedule_id: str
    trigger: str
    idempotency_key: str
    status: str
    data_status: str
    window_start: datetime
    window_end: datetime
    started_at: datetime
    completed_at: datetime
    raw_snapshot_id: str
    canonical_snapshot_id: str
    source_snapshot_id: str
    provider_observed_at: datetime | None
    ingested_at: datetime | None
    last_success_watermark_before: datetime | None
    last_success_watermark_after: datetime | None
    correlation_id: str
    accepted_count: int
    quarantined_count: int
    total_count: int
    freshness: SourceFreshnessEvidence
    message: str = ""
    api_idempotency_key: str | None = None
    retry_after: datetime | None = None
    source_snapshot_ids: tuple[str, ...] = ()
    quarantine: tuple[QuarantineRecord, ...] = ()
    lineage: tuple[LineageRecord, ...] = ()
    alerts: tuple[dict[str, Any], ...] = ()
    audit_events: tuple[dict[str, Any], ...] = ()
    tenant_id: str = ""

    def freshness_dict(self) -> dict[str, Any]:
        return self.freshness.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "provider_id": self.provider_id,
            "schedule_id": self.schedule_id,
            "trigger": self.trigger,
            "idempotency_key": self.idempotency_key,
            "api_idempotency_key": self.api_idempotency_key,
            "status": self.status,
            "data_status": self.data_status,
            "window_start": _iso(self.window_start),
            "window_end": _iso(self.window_end),
            "started_at": _iso(self.started_at),
            "completed_at": _iso(self.completed_at),
            "raw_snapshot_id": self.raw_snapshot_id,
            "canonical_snapshot_id": self.canonical_snapshot_id,
            "source_snapshot_id": self.source_snapshot_id,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "provider_observed_at": _iso(self.provider_observed_at),
            "ingested_at": _iso(self.ingested_at),
            "last_success_watermark_before": _iso(self.last_success_watermark_before),
            "last_success_watermark_after": _iso(self.last_success_watermark_after),
            "correlation_id": self.correlation_id,
            "accepted_count": self.accepted_count,
            "quarantined_count": self.quarantined_count,
            "total_count": self.total_count,
            "retry_after": _iso(self.retry_after),
            "message": self.message,
            "tenant_id": self.tenant_id,
            "freshness": self.freshness.to_dict(),
            "quarantine": [record.to_dict() for record in self.quarantine],
            "lineage": [record.to_dict() for record in self.lineage],
            "alerts": [dict(alert) for alert in self.alerts],
            "audit_events": [dict(event) for event in self.audit_events],
        }


class InMemoryIngestionRunStore:
    """Process-local store; the durable twin keeps the same public surface."""

    def __init__(self) -> None:
        self._runs: dict[str, IngestionRunRecord] = {}
        self._order: list[str] = []
        self._latest_by_provider: dict[str, str] = {}

    def save(self, record: IngestionRunRecord) -> IngestionRunRecord:
        if record.run_id not in self._runs:
            self._order.append(record.run_id)
        self._runs[record.run_id] = record
        self._latest_by_provider[record.provider_id] = record.run_id
        return record

    def get(self, run_id: str) -> IngestionRunRecord | None:
        return self._runs.get(run_id)

    def list_runs(self, *, provider_id: str | None = None) -> list[IngestionRunRecord]:
        runs = [self._runs[run_id] for run_id in self._order]
        if provider_id is not None:
            runs = [run for run in runs if run.provider_id == provider_id]
        return runs

    def latest_per_provider(self) -> list[IngestionRunRecord]:
        return [self._runs[run_id] for run_id in self._latest_by_provider.values()]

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


__all__ = [
    "IngestionRunRecord",
    "InMemoryIngestionRunStore",
    "LineageRecord",
    "QuarantineRecord",
]
