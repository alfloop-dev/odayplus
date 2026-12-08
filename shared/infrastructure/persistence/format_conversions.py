"""Durable SQL repository for brownfield store format conversion events.

Supports both PostgreSQL (``core.store_format_conversions``) and SQLite
(``store_format_conversions``) engines through one shared idempotency and
tenant-isolation implementation.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from modules.site_economics.domain.format_conversion import (
    FormatConversionConflictError,
    FormatConversionEvent,
    FormatConversionStoreNotFoundError,
    FormatConversionWriteResult,
    validate_format_conversion_event,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
)
from modules.site_economics.infrastructure.repositories import FormatConversionRepository


def _to_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def _to_int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _to_iso_date_or_none(value: Any) -> str | date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return str(value)


def _to_iso_datetime(value: Any) -> datetime | str:
    if isinstance(value, datetime):
        return value
    return str(value)


def _to_metadata_or_none(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    return json.loads(str(value))


class SqlFormatConversionRepository(FormatConversionRepository):
    """Durable SQL repository backed by ``store_format_conversions`` (PG or SQLite)."""

    def __init__(
        self,
        engine: Any,
        *,
        format_registry: TargetFormatRegistry | None = None,
    ) -> None:
        self.engine = engine
        self._format_registry = format_registry or DEFAULT_FORMAT_REGISTRY
        self._is_pg = getattr(engine, "dialect", "sqlite") == "postgresql"
        self._table = "core.store_format_conversions" if self._is_pg else "store_format_conversions"
        self._stores_table = "core.stores" if self._is_pg else "stores"

    def _row_to_event(self, row: Any) -> FormatConversionEvent:
        return FormatConversionEvent(
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            store_id=str(row["store_id"]),
            tenant_id=str(row["tenant_id"]),
            from_format_code=str(row["from_format_code"]),
            to_format_code=str(row["to_format_code"]),
            conversion_start_date=_to_iso_date_or_none(row["conversion_start_date"]),  # type: ignore[arg-type]
            conversion_completed_date=_to_iso_date_or_none(row["conversion_completed_date"]),  # type: ignore[arg-type]
            remodeling_capex=float(row["remodeling_capex"]),
            downtime_days=int(row["downtime_days"]),
            residual_value=_to_float_or_none(row["residual_value"]),
            disposal_cost=_to_float_or_none(row["disposal_cost"]),
            effective_date=_to_iso_date_or_none(row["effective_date"]),  # type: ignore[arg-type]
            closure_start_date=_to_iso_date_or_none(row["closure_start_date"]),  # type: ignore[arg-type]
            closure_end_date=_to_iso_date_or_none(row["closure_end_date"]),  # type: ignore[arg-type]
            ramp_months=_to_int_or_none(row["ramp_months"]),
            ramp_curve_id=str(row["ramp_curve_id"]) if row["ramp_curve_id"] is not None else None,
            daily_baseline_revenue=_to_float_or_none(row["daily_baseline_revenue"]),
            conversion_reason=(
                str(row["conversion_reason"]) if row["conversion_reason"] is not None else None
            ),
            approved_by=str(row["approved_by"]) if row["approved_by"] is not None else None,
            event_source=str(row["event_source"]),
            event_source_version=str(row["event_source_version"]),
            recorded_at=_to_iso_datetime(row["recorded_at"]),  # type: ignore[arg-type]
            idempotency_key=(
                str(row["idempotency_key"]) if row["idempotency_key"] is not None else None
            ),
            metadata=_to_metadata_or_none(row["metadata_json"]),
        )

    def record_event(self, event: FormatConversionEvent) -> FormatConversionWriteResult:
        validate_format_conversion_event(event, format_registry=self._format_registry)

        with self.engine.transaction():
            # Trust boundary: confirm store exists and belongs to the event's tenant.
            store_row = self.engine.query_one(
                f"SELECT store_id, tenant_id FROM {self._stores_table} WHERE store_id = ?",  # nosec B608 -- table name is fixed internal constant
                (event.store_id,),
            )
            if store_row is None or str(store_row["tenant_id"]) != event.tenant_id:
                raise FormatConversionStoreNotFoundError(
                    f"FORMAT_CONVERSION_STORE_NOT_FOUND: store '{event.store_id}' not found in tenant '{event.tenant_id}'"
                )

            existing = self._existing_write_result(event)
            if existing is not None:
                return existing

            metadata_encoded = (
                json.dumps(event.metadata, sort_keys=True, separators=(",", ":"), allow_nan=False)
                if event.metadata is not None
                else None
            )
            metadata_placeholder = "CAST(? AS jsonb)" if self._is_pg else "?"
            inserted = self.engine.execute(
                f"INSERT INTO {self._table} ("  # nosec B608 -- table name is fixed internal constant
                "conversion_id, event_id, event_type, store_id, tenant_id, "
                "from_format_code, to_format_code, conversion_start_date, conversion_completed_date, "
                "remodeling_capex, downtime_days, residual_value, disposal_cost, "
                "effective_date, closure_start_date, closure_end_date, "
                "ramp_months, ramp_curve_id, daily_baseline_revenue, "
                "conversion_reason, approved_by, event_source, event_source_version, "
                "recorded_at, idempotency_key, metadata_json"
                ") VALUES ("
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                f"{metadata_placeholder}"
                ") ON CONFLICT DO NOTHING",
                (
                    event.event_id,
                    event.event_id,
                    event.event_type,
                    event.store_id,
                    event.tenant_id,
                    event.from_format_code,
                    event.to_format_code,
                    event.conversion_start_date.isoformat(),
                    (
                        event.conversion_completed_date.isoformat()
                        if event.conversion_completed_date is not None
                        else None
                    ),
                    event.remodeling_capex,
                    event.downtime_days,
                    event.residual_value,
                    event.disposal_cost,
                    event.effective_date.isoformat() if event.effective_date is not None else None,
                    (
                        event.closure_start_date.isoformat()
                        if event.closure_start_date is not None
                        else None
                    ),
                    (
                        event.closure_end_date.isoformat()
                        if event.closure_end_date is not None
                        else None
                    ),
                    event.ramp_months,
                    event.ramp_curve_id,
                    event.daily_baseline_revenue,
                    event.conversion_reason,
                    event.approved_by,
                    event.event_source,
                    event.event_source_version,
                    event.recorded_at.isoformat(),
                    event.idempotency_key,
                    metadata_encoded,
                ),
            )
            if int(getattr(inserted, "rowcount", 0)) > 0:
                return FormatConversionWriteResult(event=event, created=True, deduplicated_by=None)

            # A concurrent writer committed the same event_id or (tenant_id,
            # idempotency_key) after the lookup above. The insert waited for it
            # and did nothing; resolve against the committed row with the same
            # identity and payload rules instead of surfacing a unique violation.
            existing = self._existing_write_result(event)
            if existing is not None:
                return existing
            raise FormatConversionConflictError(
                f"FORMAT_CONVERSION_EVENT_ID_CONFLICT: event_id '{event.event_id}' "
                "conflicted on insert without a resolvable committed event"
            )

    def _existing_write_result(
        self, event: FormatConversionEvent
    ) -> FormatConversionWriteResult | None:
        """Resolve ``event`` against an already committed row, or ``None`` if absent."""
        # Rule 1 (Primary): deduplicate on event_id (always applied).
        existing_row = self.engine.query_one(
            f"SELECT * FROM {self._table} WHERE event_id = ?",  # nosec B608 -- table name is fixed internal constant
            (event.event_id,),
        )
        if existing_row is not None:
            existing = self._row_to_event(existing_row)
            if existing.tenant_id != event.tenant_id:
                raise FormatConversionConflictError(
                    f"FORMAT_CONVERSION_EVENT_ID_CONFLICT: event_id '{event.event_id}' belongs to another tenant"
                )
            if existing.canonical_payload_json() != event.canonical_payload_json():
                raise FormatConversionConflictError(
                    f"FORMAT_CONVERSION_EVENT_ID_CONFLICT: conflicting payload for event_id '{event.event_id}'"
                )
            return FormatConversionWriteResult(
                event=existing, created=False, deduplicated_by="event_id"
            )

        # Rule 2 (Secondary): deduplicate on (tenant_id, idempotency_key) ONLY when
        # idempotency_key is a valid non-null, non-empty string. Null/omitted keys
        # NEVER participate in secondary deduplication.
        if event.idempotency_key is not None:
            sec_row = self.engine.query_one(
                f"SELECT * FROM {self._table} WHERE tenant_id = ? AND idempotency_key = ?",  # nosec B608 -- table name is fixed internal constant
                (event.tenant_id, event.idempotency_key),
            )
            if sec_row is not None:
                prior = self._row_to_event(sec_row)
                if prior.secondary_dedup_fingerprint() != event.secondary_dedup_fingerprint():
                    raise FormatConversionConflictError(
                        f"FORMAT_CONVERSION_IDEMPOTENCY_KEY_CONFLICT: conflicting payload for idempotency_key '{event.idempotency_key}'"
                    )
                return FormatConversionWriteResult(
                    event=prior, created=False, deduplicated_by="idempotency_key"
                )
        return None

    def get_by_event_id(self, event_id: str, *, tenant_id: str) -> FormatConversionEvent | None:
        try:
            UUID(event_id)
            UUID(tenant_id)
        except ValueError:
            return None
        row = self.engine.query_one(
            f"SELECT * FROM {self._table} WHERE event_id = ? AND tenant_id = ?",  # nosec B608 -- table name is fixed internal constant
            (event_id, tenant_id),
        )
        return self._row_to_event(row) if row is not None else None

    def list_by_store(self, store_id: str, *, tenant_id: str) -> list[FormatConversionEvent]:
        try:
            UUID(store_id)
            UUID(tenant_id)
        except ValueError:
            return []
        rows = self.engine.query(
            f"SELECT * FROM {self._table} WHERE tenant_id = ? AND store_id = ? "  # nosec B608 -- table name is fixed internal constant
            "ORDER BY conversion_start_date ASC, recorded_at ASC, event_id ASC",
            (tenant_id, store_id),
        )
        return [self._row_to_event(row) for row in rows]

    def list_by_tenant(self, tenant_id: str) -> list[FormatConversionEvent]:
        try:
            UUID(tenant_id)
        except ValueError:
            return []
        rows = self.engine.query(
            f"SELECT * FROM {self._table} WHERE tenant_id = ? "  # nosec B608 -- table name is fixed internal constant
            "ORDER BY conversion_start_date ASC, recorded_at ASC, event_id ASC",
            (tenant_id,),
        )
        return [self._row_to_event(row) for row in rows]
