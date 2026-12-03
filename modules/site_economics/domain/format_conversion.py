"""Brownfield store format conversion event contract and ramp curve registry.

Implements the versioned FORMAT_CONVERSION event contract (ODP-FR-SITE-001 /
WP-31) strictly for brownfield conversions of EXISTING stores. Greenfield new
store openings continue to use ``SimulationInput`` and MUST NOT be conflated
with format conversion events.

Missing-vs-zero semantics:
- ``None`` means unknown / unmeasured and MUST NEVER be substituted with ``0``
  or a greenfield default.
- ``0`` means explicitly measured and confirmed zero.

Idempotency semantics (two rules only):
1. Primary identity: ``event_id`` (always applied). Replaying the same
   ``event_id`` with an identical payload is idempotent; a conflicting payload
   under an existing ``event_id`` raises ``FormatConversionConflictError``.
2. Secondary deduplication: ``idempotency_key`` participates ONLY when supplied
   as a valid non-null, non-empty string (scoped by ``tenant_id``). An empty or
   whitespace-only string is a validation error and is NEVER normalized to
   ``None``. Events with ``idempotency_key=None`` (or omitted) deduplicate on
   ``event_id`` alone and NEVER collapse with each other.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
)
from modules.site_economics.domain.models import RampCurveSpec

FORMAT_CONVERSION_EVENT_TYPE = "FORMAT_CONVERSION"
FORMAT_CONVERSION_CONTRACT_ID = "odayplus.store-format-conversion.v1"
FORMAT_CONVERSION_CONTRACT_VERSION = "1.0.0"

REQUIRED_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "event_id",
        "event_type",
        "store_id",
        "tenant_id",
        "from_format_code",
        "to_format_code",
        "conversion_start_date",
        "remodeling_capex",
        "downtime_days",
        "event_source",
        "event_source_version",
        "recorded_at",
    }
)

OPTIONAL_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "conversion_completed_date",
        "residual_value",
        "disposal_cost",
        "effective_date",
        "closure_start_date",
        "closure_end_date",
        "ramp_months",
        "ramp_curve_id",
        "daily_baseline_revenue",
        "conversion_reason",
        "approved_by",
        "idempotency_key",
        "metadata",
    }
)

FORMAT_CONVERSION_SCHEMA_FIELDS: frozenset[str] = REQUIRED_EVENT_FIELDS | OPTIONAL_EVENT_FIELDS


class FormatConversionError(ValueError):
    """Base error for store format conversion contract and persistence."""


class FormatConversionValidationError(FormatConversionError):
    """Raised when a format conversion event or parameter violates contract rules."""


class FormatConversionConflictError(FormatConversionError):
    """Raised on conflicting payload replay for an existing event_id or idempotency_key."""


class FormatConversionStoreNotFoundError(FormatConversionError):
    """Raised when target store_id does not exist or does not belong to tenant_id."""


def _require_uuid(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: must be a canonical UUID string"
        )
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: invalid UUID '{value}'"
        ) from exc
    return str(parsed)


def _require_nonempty_str(value: Any, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: must be a non-empty string"
        )
    if value != value.strip():
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: must not have leading or trailing whitespace"
        )
    return value


def _optional_nonempty_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_nonempty_str(value, field_name)


def _require_nonnegative_number(value: Any, field_name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or float(value) < 0.0:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: must be a finite number >= 0"
        )
    amount = float(value)
    return 0.0 if amount == 0.0 else amount


def _optional_nonnegative_number(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _require_nonnegative_number(value, field_name)


# Monetary columns are stored as NUMERIC(14, 2). Inputs with more precision or
# magnitude than the column holds are rejected here instead of being rounded by
# the database, and signed zero (-0.0) is canonicalized to 0.0, so a stored
# amount always equals the submitted amount and a replayed payload compares
# equal after the SQL round trip.
MONEY_DECIMAL_PLACES = 2
MONEY_EXCLUSIVE_UPPER_BOUND = Decimal(10) ** 12


def _require_money(value: Any, field_name: str) -> float:
    amount = _require_nonnegative_number(value, field_name)
    exact = Decimal(value) if type(value) is int else Decimal(repr(amount))
    if exact.as_tuple().exponent < -MONEY_DECIMAL_PLACES:  # type: ignore[operator]
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: "
            f"must have at most {MONEY_DECIMAL_PLACES} decimal places"
        )
    if exact >= MONEY_EXCLUSIVE_UPPER_BOUND:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: "
            f"must be less than {MONEY_EXCLUSIVE_UPPER_BOUND}"
        )
    return amount


def _optional_money(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    return _require_money(value, field_name)


def _require_nonnegative_int(value: Any, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: must be an integer >= 0"
        )
    return value


def _optional_nonnegative_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    return _require_nonnegative_int(value, field_name)


def _parse_iso_date(value: Any, field_name: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if type(value) is str and value and value == value.strip():
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: expected ISO date YYYY-MM-DD"
            ) from exc
    raise FormatConversionValidationError(
        f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: expected ISO date string or date"
    )


def _optional_iso_date(value: Any, field_name: str) -> date | None:
    if value is None:
        return None
    return _parse_iso_date(value, field_name)


def _parse_iso_datetime(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: timestamp must include timezone offset"
            )
        return value
    if type(value) is str and value and value == value.strip():
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: expected ISO-8601 datetime"
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: timestamp must include timezone offset"
            )
        return parsed
    raise FormatConversionValidationError(
        f"FORMAT_CONVERSION_INVALID_{field_name.upper()}: expected timezone-aware datetime"
    )


def _validate_json_value(value: Any, path: str) -> None:
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_METADATA: non-finite float at {path}"
            )
        return
    if type(value) in (list, tuple):
        for idx, item in enumerate(value):
            _validate_json_value(item, f"{path}[{idx}]")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise FormatConversionValidationError(
                    f"FORMAT_CONVERSION_INVALID_METADATA: non-string key at {path}"
                )
            _validate_json_value(item, f"{path}.{key}")
        return
    raise FormatConversionValidationError(
        f"FORMAT_CONVERSION_INVALID_METADATA: unsupported value type at {path}"
    )


def _validate_metadata(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise FormatConversionValidationError(
            "FORMAT_CONVERSION_INVALID_METADATA: metadata must be a JSON object or null"
        )
    result: dict[str, Any] = {}
    for key, item in value.items():
        if type(key) is not str:
            raise FormatConversionValidationError(
                "FORMAT_CONVERSION_INVALID_METADATA: metadata keys must be strings"
            )
        if key in FORMAT_CONVERSION_SCHEMA_FIELDS:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_METADATA: metadata must not duplicate top-level field '{key}'"
            )
        _validate_json_value(item, f"metadata.{key}")
        result[key] = deepcopy(item)
    return result


def _canonical_metadata_numbers(value: Any) -> Any:
    """Use the same JSON number for values that JSONB stores as an integer."""
    if isinstance(value, Mapping):
        return {key: _canonical_metadata_numbers(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical_metadata_numbers(item) for item in value]
    if type(value) is float and value.is_integer():
        # Use the submitted JSON decimal, not the binary float's integer expansion.
        return int(Decimal(str(value)))
    return value


@dataclass(frozen=True, slots=True)
class FormatConversionEvent:
    """Validated store format conversion event (12 required + 13 optional fields)."""

    # Required fields (12)
    event_id: str
    store_id: str
    tenant_id: str
    from_format_code: str
    to_format_code: str
    conversion_start_date: date
    remodeling_capex: float
    downtime_days: int
    event_source: str
    event_source_version: str
    recorded_at: datetime
    event_type: str = FORMAT_CONVERSION_EVENT_TYPE

    # Optional fields (13) — None means unknown/unmeasured, NEVER zero.
    conversion_completed_date: date | None = None
    residual_value: float | None = None
    disposal_cost: float | None = None
    effective_date: date | None = None
    closure_start_date: date | None = None
    closure_end_date: date | None = None
    ramp_months: int | None = None
    ramp_curve_id: str | None = None
    daily_baseline_revenue: float | None = None
    conversion_reason: str | None = None
    approved_by: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", _require_uuid(self.event_id, "event_id"))
        if self.event_type != FORMAT_CONVERSION_EVENT_TYPE:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_INVALID_EVENT_TYPE: expected '{FORMAT_CONVERSION_EVENT_TYPE}', got {self.event_type!r}"
            )
        object.__setattr__(self, "store_id", _require_uuid(self.store_id, "store_id"))
        object.__setattr__(self, "tenant_id", _require_uuid(self.tenant_id, "tenant_id"))

        from_code = _require_nonempty_str(self.from_format_code, "from_format_code")
        to_code = _require_nonempty_str(self.to_format_code, "to_format_code")
        if from_code.upper() == to_code.upper():
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_SAME_FORMAT: from_format_code and to_format_code must differ ('{from_code}')"
            )
        object.__setattr__(self, "from_format_code", from_code)
        object.__setattr__(self, "to_format_code", to_code)

        start_date = _parse_iso_date(self.conversion_start_date, "conversion_start_date")
        completed_date = _optional_iso_date(
            self.conversion_completed_date, "conversion_completed_date"
        )
        if completed_date is not None and completed_date < start_date:
            raise FormatConversionValidationError(
                "FORMAT_CONVERSION_INVALID_DATE_RANGE: conversion_completed_date cannot precede conversion_start_date"
            )
        object.__setattr__(self, "conversion_start_date", start_date)
        object.__setattr__(self, "conversion_completed_date", completed_date)

        object.__setattr__(
            self,
            "remodeling_capex",
            _require_money(self.remodeling_capex, "remodeling_capex"),
        )
        object.__setattr__(
            self,
            "downtime_days",
            _require_nonnegative_int(self.downtime_days, "downtime_days"),
        )
        object.__setattr__(
            self,
            "residual_value",
            _optional_money(self.residual_value, "residual_value"),
        )
        object.__setattr__(
            self,
            "disposal_cost",
            _optional_money(self.disposal_cost, "disposal_cost"),
        )
        object.__setattr__(
            self,
            "effective_date",
            _optional_iso_date(self.effective_date, "effective_date"),
        )

        closure_start = _optional_iso_date(self.closure_start_date, "closure_start_date")
        closure_end = _optional_iso_date(self.closure_end_date, "closure_end_date")
        if closure_start is not None and closure_end is not None and closure_end < closure_start:
            raise FormatConversionValidationError(
                "FORMAT_CONVERSION_INVALID_CLOSURE_RANGE: closure_end_date cannot precede closure_start_date"
            )
        object.__setattr__(self, "closure_start_date", closure_start)
        object.__setattr__(self, "closure_end_date", closure_end)

        object.__setattr__(
            self,
            "ramp_months",
            _optional_nonnegative_int(self.ramp_months, "ramp_months"),
        )
        object.__setattr__(
            self,
            "ramp_curve_id",
            _optional_nonempty_str(self.ramp_curve_id, "ramp_curve_id"),
        )
        object.__setattr__(
            self,
            "daily_baseline_revenue",
            _optional_money(self.daily_baseline_revenue, "daily_baseline_revenue"),
        )
        object.__setattr__(
            self,
            "conversion_reason",
            _optional_nonempty_str(self.conversion_reason, "conversion_reason"),
        )
        object.__setattr__(
            self,
            "approved_by",
            _optional_nonempty_str(self.approved_by, "approved_by"),
        )
        object.__setattr__(
            self,
            "event_source",
            _require_nonempty_str(self.event_source, "event_source"),
        )
        object.__setattr__(
            self,
            "event_source_version",
            _require_nonempty_str(self.event_source_version, "event_source_version"),
        )
        object.__setattr__(
            self,
            "recorded_at",
            _parse_iso_datetime(self.recorded_at, "recorded_at"),
        )

        # R7 rule: empty string idempotency_key is a validation error and MUST NOT
        # be normalized to None.
        if self.idempotency_key is not None:
            if type(self.idempotency_key) is not str or not self.idempotency_key.strip():
                raise FormatConversionValidationError(
                    "FORMAT_CONVERSION_INVALID_IDEMPOTENCY_KEY: idempotency_key must be null/omitted or a non-empty string"
                )
            if self.idempotency_key != self.idempotency_key.strip():
                raise FormatConversionValidationError(
                    "FORMAT_CONVERSION_INVALID_IDEMPOTENCY_KEY: idempotency_key must not have leading or trailing whitespace"
                )

        object.__setattr__(self, "metadata", _validate_metadata(self.metadata))

    @property
    def effective_closure_start_date(self) -> date:
        """Closure start date, defaulting to conversion_start_date per field dictionary."""
        return self.closure_start_date or self.conversion_start_date

    @property
    def is_simulated_data(self) -> bool:
        """True when event explicitly declares simulated data provenance."""
        if self.event_source.lower().startswith("simulated"):
            return True
        if self.metadata and (
            self.metadata.get("data_provenance") == "SIMULATED"
            or self.metadata.get("simulated") is True
        ):
            return True
        return False

    def canonical_payload_json(self) -> str:
        """Deterministic JSON representation for exact replay equivalence checks.

        ``recorded_at`` is compared as an instant (UTC), because a database
        returns the stored timestamp in its session time zone rather than the
        submitted offset. Compare exact JSON numbers in metadata regardless of
        whether JSONB returns an integer or float spelling for the same value.
        """
        payload = self.to_dict()
        payload["recorded_at"] = self.recorded_at.astimezone(UTC).isoformat()
        payload["metadata"] = _canonical_metadata_numbers(payload["metadata"])
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def secondary_dedup_fingerprint(self) -> dict[str, Any]:
        """Core business payload compared when collapsing by non-null idempotency_key."""
        return {
            "event_type": self.event_type,
            "store_id": self.store_id,
            "tenant_id": self.tenant_id,
            "from_format_code": self.from_format_code.upper(),
            "to_format_code": self.to_format_code.upper(),
            "conversion_start_date": self.conversion_start_date.isoformat(),
            "conversion_completed_date": (
                self.conversion_completed_date.isoformat()
                if self.conversion_completed_date is not None
                else None
            ),
            "remodeling_capex": float(self.remodeling_capex),
            "downtime_days": int(self.downtime_days),
            "residual_value": (
                float(self.residual_value) if self.residual_value is not None else None
            ),
            "disposal_cost": (
                float(self.disposal_cost) if self.disposal_cost is not None else None
            ),
            "effective_date": (
                self.effective_date.isoformat() if self.effective_date is not None else None
            ),
            "closure_start_date": (
                self.closure_start_date.isoformat()
                if self.closure_start_date is not None
                else None
            ),
            "closure_end_date": (
                self.closure_end_date.isoformat() if self.closure_end_date is not None else None
            ),
            "ramp_months": self.ramp_months,
            "ramp_curve_id": self.ramp_curve_id,
            "daily_baseline_revenue": (
                float(self.daily_baseline_revenue)
                if self.daily_baseline_revenue is not None
                else None
            ),
            "conversion_reason": self.conversion_reason,
            "approved_by": self.approved_by,
            "event_source": self.event_source,
            "event_source_version": self.event_source_version,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FormatConversionEvent:
        if not isinstance(data, Mapping):
            raise FormatConversionValidationError(
                "FORMAT_CONVERSION_INVALID_PAYLOAD: event payload must be an object"
            )
        unknown = sorted(set(data.keys()) - FORMAT_CONVERSION_SCHEMA_FIELDS)
        if unknown:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_ADDITIONAL_PROPERTIES: unexpected fields {unknown}"
            )
        missing = sorted(REQUIRED_EVENT_FIELDS - set(data.keys()))
        if missing:
            raise FormatConversionValidationError(
                f"FORMAT_CONVERSION_MISSING_REQUIRED: missing required fields {missing}"
            )
        return cls(
            event_id=data["event_id"],
            event_type=data["event_type"],
            store_id=data["store_id"],
            tenant_id=data["tenant_id"],
            from_format_code=data["from_format_code"],
            to_format_code=data["to_format_code"],
            conversion_start_date=data["conversion_start_date"],
            remodeling_capex=data["remodeling_capex"],
            downtime_days=data["downtime_days"],
            event_source=data["event_source"],
            event_source_version=data["event_source_version"],
            recorded_at=data["recorded_at"],
            conversion_completed_date=data.get("conversion_completed_date"),
            residual_value=data.get("residual_value"),
            disposal_cost=data.get("disposal_cost"),
            effective_date=data.get("effective_date"),
            closure_start_date=data.get("closure_start_date"),
            closure_end_date=data.get("closure_end_date"),
            ramp_months=data.get("ramp_months"),
            ramp_curve_id=data.get("ramp_curve_id"),
            daily_baseline_revenue=data.get("daily_baseline_revenue"),
            conversion_reason=data.get("conversion_reason"),
            approved_by=data.get("approved_by"),
            idempotency_key=data.get("idempotency_key"),
            metadata=data.get("metadata"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "store_id": self.store_id,
            "tenant_id": self.tenant_id,
            "from_format_code": self.from_format_code,
            "to_format_code": self.to_format_code,
            "conversion_start_date": self.conversion_start_date.isoformat(),
            "conversion_completed_date": (
                self.conversion_completed_date.isoformat()
                if self.conversion_completed_date is not None
                else None
            ),
            "remodeling_capex": float(self.remodeling_capex),
            "downtime_days": int(self.downtime_days),
            "residual_value": (
                float(self.residual_value) if self.residual_value is not None else None
            ),
            "disposal_cost": (
                float(self.disposal_cost) if self.disposal_cost is not None else None
            ),
            "effective_date": (
                self.effective_date.isoformat() if self.effective_date is not None else None
            ),
            "closure_start_date": (
                self.closure_start_date.isoformat()
                if self.closure_start_date is not None
                else None
            ),
            "closure_end_date": (
                self.closure_end_date.isoformat() if self.closure_end_date is not None else None
            ),
            "ramp_months": self.ramp_months,
            "ramp_curve_id": self.ramp_curve_id,
            "daily_baseline_revenue": (
                float(self.daily_baseline_revenue)
                if self.daily_baseline_revenue is not None
                else None
            ),
            "conversion_reason": self.conversion_reason,
            "approved_by": self.approved_by,
            "event_source": self.event_source,
            "event_source_version": self.event_source_version,
            "recorded_at": self.recorded_at.isoformat(),
            "idempotency_key": self.idempotency_key,
            "metadata": deepcopy(self.metadata) if self.metadata is not None else None,
        }


@dataclass(frozen=True, slots=True)
class FormatConversionWriteResult:
    """Outcome of an idempotent conversion event write."""

    event: FormatConversionEvent
    created: bool
    deduplicated_by: str | None = None


def validate_format_conversion_event(
    event: FormatConversionEvent,
    *,
    format_registry: TargetFormatRegistry = DEFAULT_FORMAT_REGISTRY,
) -> None:
    """Validate event format codes against TargetFormatRegistry."""
    if not isinstance(event, FormatConversionEvent):
        raise FormatConversionValidationError(
            "FORMAT_CONVERSION_INVALID_EVENT: expected FormatConversionEvent"
        )
    if event.from_format_code.upper() == event.to_format_code.upper():
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_SAME_FORMAT: from_format_code and to_format_code must differ ('{event.from_format_code}')"
        )
    try:
        format_registry.get(event.from_format_code)
    except KeyError as exc:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_UNREGISTERED_FROM_FORMAT: '{event.from_format_code}' is not registered in TargetFormatRegistry"
        ) from exc
    try:
        format_registry.get(event.to_format_code)
    except KeyError as exc:
        raise FormatConversionValidationError(
            f"FORMAT_CONVERSION_UNREGISTERED_TO_FORMAT: '{event.to_format_code}' is not registered in TargetFormatRegistry"
        ) from exc


def validate_conversion_ramp_curve(curve: Any, *, ramp_months: int | None = None) -> str:
    """Validate the curve and its coverage when the event's duration is known."""
    if not isinstance(curve, RampCurveSpec):
        raise FormatConversionValidationError(
            "CONVERSION_RAMP_INVALID: curve must be a RampCurveSpec"
        )
    spec_id = _require_nonempty_str(curve.spec_id, "ramp_curve_id")
    _require_nonempty_str(curve.version, "ramp_curve_version")
    if not curve.monthly_multipliers:
        raise FormatConversionValidationError(
            f"CONVERSION_RAMP_INVALID: curve '{spec_id}' must declare at least one monthly multiplier"
        )
    for mult in curve.monthly_multipliers:
        if type(mult) not in (int, float) or not math.isfinite(float(mult)) or float(mult) < 0.0:
            raise FormatConversionValidationError(
                f"CONVERSION_RAMP_INVALID: curve '{spec_id}' has invalid multiplier {mult!r}"
            )
    if ramp_months is not None:
        declared_months = _require_nonnegative_int(ramp_months, "ramp_months")
        if len(curve.monthly_multipliers) < declared_months:
            raise FormatConversionValidationError(
                f"CONVERSION_RAMP_INVALID: curve '{spec_id}' has {len(curve.monthly_multipliers)} "
                f"multipliers for {declared_months} declared ramp months"
            )
    return spec_id


def parse_conversion_ramp_curve(data: Any) -> RampCurveSpec:
    """Parse a conversion ramp curve record without any greenfield default.

    ``RampCurveSpec.from_dict`` keeps its greenfield behaviour of filling an
    omitted ``monthly_multipliers`` with the default greenfield ramp. A
    conversion curve record (SIMULATED bundle or a future real H04 export)
    MUST declare its multipliers explicitly; omission is rejected here so the
    conversion path never silently simulates on a greenfield curve.
    """
    if not isinstance(data, Mapping):
        raise FormatConversionValidationError(
            "CONVERSION_RAMP_INVALID: ramp curve record must be an object"
        )
    spec_id = _require_nonempty_str(data.get("spec_id"), "ramp_curve_id")
    version = _require_nonempty_str(data.get("version"), "ramp_curve_version")
    raw_multipliers = data.get("monthly_multipliers")
    if raw_multipliers is None:
        raise FormatConversionValidationError(
            f"CONVERSION_RAMP_MULTIPLIERS_REQUIRED: curve '{spec_id}' must declare "
            "monthly_multipliers explicitly; greenfield ramp is never substituted"
        )
    if not isinstance(raw_multipliers, list | tuple):
        raise FormatConversionValidationError(
            f"CONVERSION_RAMP_INVALID: curve '{spec_id}' monthly_multipliers must be a list"
        )
    curve = RampCurveSpec(
        spec_id=spec_id,
        version=version,
        monthly_multipliers=tuple(raw_multipliers),
    )
    validate_conversion_ramp_curve(curve)
    return RampCurveSpec(
        spec_id=spec_id,
        version=version,
        monthly_multipliers=tuple(float(v) for v in raw_multipliers),
    )


class ConversionRampCurveRegistry:
    """Explicit registry of brownfield post-conversion ramp curves.

    Starts empty by design: conversion simulations MUST NOT silently default to
    greenfield ``TargetFormatSpec.ramp_spec`` curves when a conversion curve is
    missing or unregistered.
    """

    def __init__(self, curves: Sequence[RampCurveSpec] = ()) -> None:
        self._curves: dict[str, RampCurveSpec] = {}
        for curve in curves:
            self.register(curve)

    def register(self, curve: RampCurveSpec) -> None:
        spec_id = validate_conversion_ramp_curve(curve)
        existing = self._curves.get(spec_id)
        if existing is not None:
            if existing != curve:
                raise FormatConversionValidationError(
                    f"CONVERSION_RAMP_IMMUTABLE: curve '{spec_id}' already registered with different parameters"
                )
            return
        self._curves[spec_id] = deepcopy(curve)

    def get(self, ramp_curve_id: str) -> RampCurveSpec:
        spec_id = _require_nonempty_str(ramp_curve_id, "ramp_curve_id")
        if spec_id not in self._curves:
            raise KeyError(f"Unknown conversion ramp curve: '{spec_id}'")
        return deepcopy(self._curves[spec_id])

    def has(self, ramp_curve_id: str) -> bool:
        return ramp_curve_id in self._curves

    def list_ids(self) -> list[str]:
        return sorted(self._curves.keys())

    def load_from_dicts(self, items: Sequence[Mapping[str, Any]]) -> None:
        for item in items:
            self.register(parse_conversion_ramp_curve(item))
