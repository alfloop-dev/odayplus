"""Freshness evidence recorded by the retired external-source fetch.

Only the persisted type remains; odayplus schedules and performs no fetch.
Durable ingestion runs are pickled, and each stored record names this class by
its import path, so moving or renaming it makes the retained history unreadable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class SourceFreshnessEvidence:
    provider_id: str
    source_snapshot_id: str
    data_status: str
    provider_observed_at: datetime | None
    ingested_at: datetime | None
    freshness_sla_seconds: int
    correlation_id: str
    quality_flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "source_snapshot_id": self.source_snapshot_id,
            "data_status": self.data_status,
            "provider_observed_at": self.provider_observed_at.isoformat() if self.provider_observed_at else None,
            "ingested_at": self.ingested_at.isoformat() if self.ingested_at else None,
            "freshness_sla_seconds": self.freshness_sla_seconds,
            "correlation_id": self.correlation_id,
            "quality_flags": list(self.quality_flags),
        }


__all__ = ["SourceFreshnessEvidence"]
