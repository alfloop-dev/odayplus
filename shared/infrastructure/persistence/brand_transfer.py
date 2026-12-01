"""Durable and in-memory persistence for brand-transfer observations.

Works over both :class:`SqliteEngine` (durable local/test storage) and
:class:`PostgresEngine` (production ``core.brand_transfer_observations`` via
session ``search_path``). Enforces tenant-scoped reads and idempotent upserts
keyed by ``observation_id``.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from modules.sitescore.domain.brand_transfer import (
    BrandTransferObservation,
    BrandTransferObservationRepository,
)


@dataclass
class InMemoryBrandTransferObservationRepository:
    """In-memory repository preserving tenant-scoped query semantics."""

    _observations: dict[str, BrandTransferObservation] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    def save_observation(
        self, observation: BrandTransferObservation
    ) -> BrandTransferObservation:
        with self._lock:
            existing = self._observations.get(observation.observation_id)
            if existing is not None and existing.tenant_id != observation.tenant_id:
                raise ValueError(
                    f"observation_id {observation.observation_id!r} belongs to another tenant"
                )
            self._observations[observation.observation_id] = observation
            return observation

    def get_observation(
        self, observation_id: str, *, tenant_id: str | None = None
    ) -> BrandTransferObservation | None:
        obs = self._observations.get(observation_id)
        if obs is None:
            return None
        if tenant_id is not None and obs.tenant_id != tenant_id:
            return None
        return obs

    def list_observations(
        self,
        *,
        tenant_id: str,
        geo_cell_id: str | None = None,
        target_brand_id: str | None = None,
        source_brand_id: str | None = None,
    ) -> list[BrandTransferObservation]:
        if not tenant_id:
            raise ValueError("tenant_id is required for listing brand transfer observations")
        rows = [obs for obs in self._observations.values() if obs.tenant_id == tenant_id]
        if geo_cell_id is not None:
            rows = [obs for obs in rows if obs.geo_cell_id == geo_cell_id]
        if target_brand_id is not None:
            rows = [obs for obs in rows if obs.target_brand_id == target_brand_id]
        if source_brand_id is not None:
            rows = [obs for obs in rows if obs.source_brand_id == source_brand_id]
        return sorted(
            rows,
            key=lambda item: (
                item.observation_window_end,
                item.ingested_at,
                item.observation_id,
            ),
            reverse=True,
        )

    def delete_observation(self, observation_id: str, *, tenant_id: str) -> bool:
        with self._lock:
            obs = self._observations.get(observation_id)
            if obs is None or obs.tenant_id != tenant_id:
                return False
            del self._observations[observation_id]
            return True


BRAND_TRANSFER_OBSERVATIONS_RELATION = "brand_transfer_observations"


def brand_transfer_schema_available(engine: Any) -> bool:
    """Return True iff ``engine`` exposes the brand-transfer observation relation.

    The relation is created by Alembic ``0030`` (PostgreSQL) and the SQLite
    bootstrap mirror. Until it exists, brand transfer is not composed and
    SiteScore reports record it as unmodelled (warning, no uplift) instead of
    failing every scoring job on a missing table.
    """
    query = getattr(engine, "query", None)
    if not callable(query):
        return False
    return bool(query(f"PRAGMA table_info({BRAND_TRANSFER_OBSERVATIONS_RELATION})"))


class DurableBrandTransferObservationRepository:
    """SQL repository backed by ``brand_transfer_observations`` (SQLite/PostgreSQL)."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @property
    def engine(self) -> Any:
        return self._engine

    def save_observation(
        self, observation: BrandTransferObservation
    ) -> BrandTransferObservation:
        # Enforce tenant ownership atomically inside the single UPSERT statement.
        # On a primary-key collision where the existing row belongs to another
        # tenant, the conditional DO UPDATE predicate fails to match, leaving
        # the existing tenant's row untouched and yielding rowcount == 0.
        result = self._engine.execute(
            "INSERT INTO brand_transfer_observations ("
            "  observation_id, contract_version, tenant_id, "
            "  source_brand_id, target_brand_id, source_brand_type, target_brand_type, "
            "  observation_window_start, observation_window_end, granularity, "
            "  geo_cell_id, location_type, region_code, "
            "  store_id, store_format_code, store_age_bucket, "
            "  transfer_ratio, transfer_volume, denominator_count, denominator_definition, "
            "  sample_size, min_sample_size, confidence, measurement_method, "
            "  data_quality_score, staleness_threshold_days, "
            "  source_reference, source_custodian, source_sha, ingested_at, pipeline_run_id, "
            "  data_origin, created_at, updated_at"
            ") VALUES ("
            "  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
            ") "
            "ON CONFLICT(observation_id) DO UPDATE SET "
            "  contract_version = excluded.contract_version, "
            "  source_brand_id = excluded.source_brand_id, "
            "  target_brand_id = excluded.target_brand_id, "
            "  source_brand_type = excluded.source_brand_type, "
            "  target_brand_type = excluded.target_brand_type, "
            "  observation_window_start = excluded.observation_window_start, "
            "  observation_window_end = excluded.observation_window_end, "
            "  granularity = excluded.granularity, "
            "  geo_cell_id = excluded.geo_cell_id, "
            "  location_type = excluded.location_type, "
            "  region_code = excluded.region_code, "
            "  store_id = excluded.store_id, "
            "  store_format_code = excluded.store_format_code, "
            "  store_age_bucket = excluded.store_age_bucket, "
            "  transfer_ratio = excluded.transfer_ratio, "
            "  transfer_volume = excluded.transfer_volume, "
            "  denominator_count = excluded.denominator_count, "
            "  denominator_definition = excluded.denominator_definition, "
            "  sample_size = excluded.sample_size, "
            "  min_sample_size = excluded.min_sample_size, "
            "  confidence = excluded.confidence, "
            "  measurement_method = excluded.measurement_method, "
            "  data_quality_score = excluded.data_quality_score, "
            "  staleness_threshold_days = excluded.staleness_threshold_days, "
            "  source_reference = excluded.source_reference, "
            "  source_custodian = excluded.source_custodian, "
            "  source_sha = excluded.source_sha, "
            "  ingested_at = excluded.ingested_at, "
            "  pipeline_run_id = excluded.pipeline_run_id, "
            "  data_origin = excluded.data_origin, "
            "  updated_at = CURRENT_TIMESTAMP "
            "WHERE brand_transfer_observations.tenant_id = excluded.tenant_id",
            (
                observation.observation_id,
                observation.contract_version,
                observation.tenant_id,
                observation.source_brand_id,
                observation.target_brand_id,
                observation.source_brand_type,
                observation.target_brand_type,
                observation.observation_window_start.isoformat(),
                observation.observation_window_end.isoformat(),
                observation.granularity,
                observation.geo_cell_id,
                observation.location_type,
                observation.region_code,
                observation.store_id,
                observation.store_format_code,
                observation.store_age_bucket,
                observation.transfer_ratio,
                observation.transfer_volume,
                observation.denominator_count,
                observation.denominator_definition,
                observation.sample_size,
                observation.min_sample_size,
                observation.confidence,
                observation.measurement_method,
                observation.data_quality_score,
                observation.staleness_threshold_days,
                observation.source_reference,
                observation.source_custodian,
                observation.source_sha,
                observation.ingested_at.astimezone(UTC).isoformat(),
                observation.pipeline_run_id,
                observation.data_origin,
            ),
        )
        if int(getattr(result, "rowcount", 0)) != 1:
            raise ValueError(
                f"observation_id {observation.observation_id!r} belongs to another tenant"
            )
        return observation

    def get_observation(
        self, observation_id: str, *, tenant_id: str | None = None
    ) -> BrandTransferObservation | None:
        if tenant_id is not None:
            row = self._engine.query_one(
                "SELECT * FROM brand_transfer_observations "
                "WHERE observation_id = ? AND tenant_id = ?",
                (observation_id, tenant_id),
            )
        else:
            row = self._engine.query_one(
                "SELECT * FROM brand_transfer_observations WHERE observation_id = ?",
                (observation_id,),
            )
        if row is None:
            return None
        return _row_to_observation(row)

    def list_observations(
        self,
        *,
        tenant_id: str,
        geo_cell_id: str | None = None,
        target_brand_id: str | None = None,
        source_brand_id: str | None = None,
    ) -> list[BrandTransferObservation]:
        if not tenant_id:
            raise ValueError("tenant_id is required for listing brand transfer observations")
        clauses = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if geo_cell_id is not None:
            clauses.append("geo_cell_id = ?")
            params.append(geo_cell_id)
        if target_brand_id is not None:
            clauses.append("target_brand_id = ?")
            params.append(target_brand_id)
        if source_brand_id is not None:
            clauses.append("source_brand_id = ?")
            params.append(source_brand_id)
        sql = (
            "SELECT * FROM brand_transfer_observations "  # nosec B608 -- clauses are fixed literal column predicates; values bound as ?.
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY observation_window_end DESC, ingested_at DESC, observation_id DESC"
        )
        rows = self._engine.query(sql, tuple(params))
        return [_row_to_observation(row) for row in rows]

    def delete_observation(self, observation_id: str, *, tenant_id: str) -> bool:
        result = self._engine.execute(
            "DELETE FROM brand_transfer_observations "
            "WHERE observation_id = ? AND tenant_id = ?",
            (observation_id, tenant_id),
        )
        return bool(getattr(result, "rowcount", 0))


def _row_to_observation(row: Any) -> BrandTransferObservation:
    window_start = row["observation_window_start"]
    if isinstance(window_start, str):
        window_start = date.fromisoformat(window_start)
    elif isinstance(window_start, datetime):
        window_start = window_start.date()

    window_end = row["observation_window_end"]
    if isinstance(window_end, str):
        window_end = date.fromisoformat(window_end)
    elif isinstance(window_end, datetime):
        window_end = window_end.date()

    ingested = row["ingested_at"]
    if isinstance(ingested, str):
        ingested = datetime.fromisoformat(ingested.replace("Z", "+00:00"))
    if ingested.tzinfo is None:
        ingested = ingested.replace(tzinfo=UTC)
    else:
        ingested = ingested.astimezone(UTC)

    return BrandTransferObservation(
        observation_id=str(row["observation_id"]),
        contract_version=str(row["contract_version"]),
        tenant_id=str(row["tenant_id"]),
        source_brand_id=str(row["source_brand_id"]),
        target_brand_id=str(row["target_brand_id"]),
        source_brand_type=str(row["source_brand_type"]),
        target_brand_type=str(row["target_brand_type"]),
        observation_window_start=window_start,
        observation_window_end=window_end,
        granularity=str(row["granularity"]),
        geo_cell_id=str(row["geo_cell_id"]),
        location_type=str(row["location_type"]),
        region_code=str(row["region_code"]) if row["region_code"] is not None else None,
        store_id=str(row["store_id"]) if row["store_id"] is not None else None,
        store_format_code=(
            str(row["store_format_code"]) if row["store_format_code"] is not None else None
        ),
        store_age_bucket=(
            str(row["store_age_bucket"]) if row["store_age_bucket"] is not None else None
        ),
        transfer_ratio=(
            float(row["transfer_ratio"]) if row["transfer_ratio"] is not None else None
        ),
        transfer_volume=(
            int(row["transfer_volume"]) if row["transfer_volume"] is not None else None
        ),
        denominator_count=(
            int(row["denominator_count"]) if row["denominator_count"] is not None else None
        ),
        denominator_definition=str(row["denominator_definition"]),
        sample_size=int(row["sample_size"]) if row["sample_size"] is not None else None,
        min_sample_size=int(row["min_sample_size"]),
        confidence=float(row["confidence"]) if row["confidence"] is not None else None,
        measurement_method=str(row["measurement_method"]),
        data_quality_score=(
            float(row["data_quality_score"]) if row["data_quality_score"] is not None else None
        ),
        staleness_threshold_days=int(row["staleness_threshold_days"]),
        source_reference=str(row["source_reference"]),
        source_custodian=str(row["source_custodian"]),
        source_sha=str(row["source_sha"]) if row["source_sha"] is not None else None,
        ingested_at=ingested,
        pipeline_run_id=(
            str(row["pipeline_run_id"]) if row["pipeline_run_id"] is not None else None
        ),
        data_origin=str(row["data_origin"]),
    )


__all__ = [
    "BRAND_TRANSFER_OBSERVATIONS_RELATION",
    "BrandTransferObservationRepository",
    "DurableBrandTransferObservationRepository",
    "InMemoryBrandTransferObservationRepository",
    "brand_transfer_schema_available",
]
