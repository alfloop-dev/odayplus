from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum, StrEnum
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid4, uuid5

import numpy as np

from modules.forecastops.model_contract import FORECASTOPS_HORIZON_WEEKS
from shared.governance import (
    DecisionPolicy,
    DecisionPolicyRepository,
    resolve_policy,
)


class ForecastOpsError(ValueError):
    """Raised when a ForecastOps lifecycle transition is invalid."""


class ForecastOpsNotFoundError(ForecastOpsError):
    """Raised when an alert or handoff referenced by id does not exist."""


class ForecastEngineError(ForecastOpsError):
    """Raised when a selected forecast engine cannot produce a forecast."""


class ForecastEngineUnavailableError(ForecastEngineError):
    """Raised when an explicitly selected OSS engine is unavailable."""


class ForecastEngineInputError(ForecastEngineError):
    """Raised when an OSS engine cannot safely fit the supplied history."""


FORECASTOPS_MODEL_VERSION = "forecastops-baseline-v1"
FORECASTOPS_FEATURE_VERSION = "store-machine-timeseries-view-v1"
FOUR_LIGHT_POLICY_VERSION = "four-light-policy-v1"
FORECAST_ALERT_POLICY_ID = "four-light-policy"
FORECAST_ALERT_POLICY_KIND = "forecast_alert"
FORECAST_ALERT_POLICY_SEMVER = "1.0.0"
FORECAST_HORIZON_WEEKS = FORECASTOPS_HORIZON_WEEKS

# Standard-normal quantile z_{0.90}; the P10/P90 band half-width is z * residual
# coefficient of variation, i.e. a proper 80% central prediction interval.
_P10_P90_Z = 1.2815515594457831
# The empirically derived spread is clamped to a sane band so a perfectly linear
# (residual-free) series still shows a non-zero interval and a very noisy series
# does not explode the band.
_MIN_PREDICTION_SPREAD = 0.05
_MAX_PREDICTION_SPREAD = 0.45
# Series too short to estimate volatility reliably fall back to a wide default.
_SMALL_SAMPLE_SPREAD = 0.28
_MIN_VOLATILITY_POINTS = 3


class AlertLevel(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    ORANGE = "orange"
    RED = "red"
    UNKNOWN = "unknown"


class OperationalDimension(StrEnum):
    REVENUE = "revenue"
    UNIT_COST = "unit_cost"
    CS_TOPIC = "cs_topic"
    EQUIPMENT_DOWNTIME = "equipment_downtime"


@dataclass(frozen=True)
class OperationalDimensionSpec:
    dimension: OperationalDimension
    light_dimension: str
    label: str
    unit: str
    numerator_label: str
    denominator_label: str
    window: str
    operator: str
    source: str
    alert_reason_code: str
    default_thresholds: Mapping[str, float]
    default_max_staleness_days: int
    window_days: int
    actual_label: str
    baseline_label: str
    metric_kind: str = "deviation"
    numerator_unit: str = ""
    denominator_unit: str = ""
    metric_value_label: str = ""
    # Both relative deviations and direct ratios are dimensionless. ``unit``
    # describes the observed/forecast quantity, not the policy comparison.
    metric_value_unit: str = "ratio"
    formula_label: str = ""
    model_trained: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension.value,
            "light_dimension": self.light_dimension,
            "label": self.label,
            "unit": self.unit,
            "metric_kind": self.metric_kind,
            "numerator_label": self.numerator_label,
            "numerator_unit": self.numerator_unit,
            "denominator_label": self.denominator_label,
            "denominator_unit": self.denominator_unit,
            "metric_value_label": self.metric_value_label,
            "metric_value_unit": self.metric_value_unit,
            "formula_label": self.formula_label,
            "window": self.window,
            "operator": self.operator,
            "source": self.source,
            "alert_reason_code": self.alert_reason_code,
            "max_staleness_days": self.default_max_staleness_days,
            "thresholds": [
                {"level": level.upper(), "op": self.operator, "value": value}
                for level, value in (
                    ("red", self.default_thresholds["red"]),
                    ("orange", self.default_thresholds["orange"]),
                    ("yellow", self.default_thresholds["yellow"]),
                )
            ],
            "model_trained": self.model_trained,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "key": self.dimension.value,
            "lightDimension": self.light_dimension,
            "label": self.label,
            "unit": self.unit,
            "metricKind": self.metric_kind,
            "numeratorLabel": self.numerator_label,
            "numeratorUnit": self.numerator_unit,
            "denominatorLabel": self.denominator_label,
            "denominatorUnit": self.denominator_unit,
            "metricValueLabel": self.metric_value_label,
            "metricValueUnit": self.metric_value_unit,
            "formulaLabel": self.formula_label,
            "window": self.window,
            "operator": self.operator,
            "source": self.source,
        }


OPERATIONAL_DIMENSIONS: dict[str, OperationalDimensionSpec] = {
    OperationalDimension.REVENUE.value: OperationalDimensionSpec(
        dimension=OperationalDimension.REVENUE,
        light_dimension="demand",
        label="營收",
        unit="TWD",
        numerator_label="實際營收",
        denominator_label="SiteScore P50 基準營收",
        window="7d_trailing",
        operator="<=",
        source="forecastops.alerts",
        alert_reason_code="sitescore_gap",
        default_thresholds={"yellow": -0.10, "orange": -0.20, "red": -0.35},
        default_max_staleness_days=2,
        window_days=7,
        actual_label="實際營收",
        baseline_label="SiteScore P50 基準",
        metric_kind="deviation",
        numerator_unit="TWD",
        denominator_unit="TWD",
        metric_value_label="相對基準差距",
        formula_label="(實際營收 - SiteScore P50 基準) / SiteScore P50 基準",
    ),
    OperationalDimension.UNIT_COST.value: OperationalDimensionSpec(
        dimension=OperationalDimension.UNIT_COST,
        light_dimension="margin",
        label="費用單位量",
        unit="TWD/unit",
        numerator_label="實際單位費用",
        denominator_label="基準單位費用",
        window="rolling_7d",
        operator=">=",
        source="forecastops.alerts.unit_cost",
        alert_reason_code="unit_cost_deviation",
        default_thresholds={"yellow": 0.10, "orange": 0.20, "red": 0.35},
        default_max_staleness_days=2,
        window_days=7,
        actual_label="實際單位費用",
        baseline_label="基準單位費用",
        metric_kind="deviation",
        numerator_unit="TWD/unit",
        denominator_unit="TWD/unit",
        metric_value_label="相對基準偏離",
        formula_label="(實際單位費用 - 基準單位費用) / 基準單位費用",
    ),
    OperationalDimension.CS_TOPIC.value: OperationalDimensionSpec(
        dimension=OperationalDimension.CS_TOPIC,
        light_dimension="staffing",
        label="客服主題",
        unit="ratio",
        numerator_label="主題客訴案件數",
        denominator_label="總服務訂單數",
        window="rolling_7d",
        operator=">=",
        source="forecastops.alerts.cs_topic",
        alert_reason_code="cs_topic_spike",
        default_thresholds={"yellow": 0.03, "orange": 0.06, "red": 0.10},
        default_max_staleness_days=2,
        window_days=7,
        actual_label="客服主題客訴比率",
        baseline_label="總服務訂單數",
        metric_kind="ratio",
        numerator_unit="件",
        denominator_unit="筆",
        metric_value_label="客服主題客訴比率",
        formula_label="主題客訴案件數 / 總服務訂單數",
    ),
    OperationalDimension.EQUIPMENT_DOWNTIME.value: OperationalDimensionSpec(
        dimension=OperationalDimension.EQUIPMENT_DOWNTIME,
        light_dimension="operations",
        label="設備停機",
        unit="ratio",
        numerator_label="設備停機總分鐘數",
        denominator_label="應稼動總分鐘數",
        window="rolling_24h",
        operator=">=",
        source="forecastops.alerts.equipment_downtime",
        alert_reason_code="equipment_downtime_excess",
        default_thresholds={"yellow": 0.05, "orange": 0.12, "red": 0.20},
        default_max_staleness_days=1,
        window_days=1,
        actual_label="設備停機比率",
        baseline_label="應稼動總分鐘數",
        metric_kind="ratio",
        numerator_unit="分鐘",
        denominator_unit="分鐘",
        metric_value_label="設備停機比率",
        formula_label="設備停機總分鐘數 / 應稼動總分鐘數",
    ),
}

LIGHT_DIMENSION_SPECS: dict[str, OperationalDimensionSpec] = {
    spec.light_dimension: spec for spec in OPERATIONAL_DIMENSIONS.values()
}

_REASON_CODE_TO_DIMENSION: dict[str, OperationalDimensionSpec] = {
    spec.alert_reason_code: spec
    for spec in OPERATIONAL_DIMENSIONS.values()
    if spec.dimension is not OperationalDimension.REVENUE
}

FORECAST_RECOMMENDED_ACTIONS: tuple[str, ...] = (
    "inspect_machine_uptime",
    "review_staffing",
    "open_recovery_plan",
    "launch_local_promotion",
    "review_price_packaging",
    "review_local_demand",
    "create_intervention_candidate",
    "review_unit_cost_drivers",
    "triage_cs_topic_cluster",
    "dispatch_equipment_maintenance",
)

#: Non-revenue event producers record an observed window value, not a forecast.
OBSERVED_WINDOW_VALUE_KIND = "observed_window"

_UNKNOWN_REASON_CODES = frozenset({"missing_data", "zero_denominator", "missing_baseline", "missing_denominator"})


def resolve_operational_dimension(key: str | None) -> OperationalDimensionSpec | None:
    """Resolve either an operational dimension key or a Store Ops light key."""
    normalized = str(key or "").strip().lower()
    if not normalized:
        return None
    if normalized in OPERATIONAL_DIMENSIONS:
        return OPERATIONAL_DIMENSIONS[normalized]
    return LIGHT_DIMENSION_SPECS.get(normalized)


def _alert_attr_or_key(alert: Any, key: str, default: Any = None) -> Any:
    value = alert.get(key, default) if isinstance(alert, Mapping) else getattr(alert, key, default)
    if isinstance(value, Enum):
        return value.value
    return default if value is None else value


def resolve_alert_dimension(alert: Any) -> OperationalDimensionSpec | None:
    """Determine which operational dimension owns an alert.

    An explicit but unrecognized dimension marker returns ``None`` so callers
    fail closed instead of silently coercing non-revenue alerts into ``demand``.
    Legacy alerts without any dimension marker fall back to ``revenue``.
    """
    evidence = (
        alert.get("evidence_json")
        if isinstance(alert, Mapping)
        else getattr(alert, "evidence_json", None)
    )
    if isinstance(evidence, Mapping):
        for marker_key in ("light_dimension", "operational_dimension", "target_metric"):
            if marker_key in evidence and evidence[marker_key] not in {None, ""}:
                return resolve_operational_dimension(str(evidence[marker_key]))
    reason = str(_alert_attr_or_key(alert, "alert_reason_code", "") or "").strip().lower()
    if reason in _REASON_CODE_TO_DIMENSION:
        return _REASON_CODE_TO_DIMENSION[reason]
    return OPERATIONAL_DIMENSIONS[OperationalDimension.REVENUE.value]


def alert_is_unknown_observation(alert: Any) -> tuple[bool, str | None]:
    """Return ``(True, reason)`` when an alert represents unknown/unmeasurable data."""
    level = str(_alert_attr_or_key(alert, "alert_level", "") or "").strip().lower()
    evidence = (
        alert.get("evidence_json")
        if isinstance(alert, Mapping)
        else getattr(alert, "evidence_json", None)
    )
    reason = str(_alert_attr_or_key(alert, "alert_reason_code", "") or "").strip().lower()
    unknown_reason: str | None = None
    observation_status = ""
    if isinstance(evidence, Mapping):
        observation_status = str(evidence.get("observation_status") or "").strip().lower()
        raw_unknown_reason = evidence.get("unknown_reason")
        if isinstance(raw_unknown_reason, str) and raw_unknown_reason.strip():
            unknown_reason = raw_unknown_reason.strip().lower()
    if level == AlertLevel.UNKNOWN.value or observation_status == "unknown" or reason in _UNKNOWN_REASON_CODES:
        return True, unknown_reason or (reason if reason in _UNKNOWN_REASON_CODES else "missing_data")
    return False, None


def is_green_alert_level(level: object) -> bool:
    """Return whether a stored alert level is GREEN (inside the expected band).

    Every scoring run persists an ``Alert`` row, but GREEN is the normal
    forecast outcome rather than something an operator must act on. Consumers
    that build queues, notifications, risk views or precision denominators use
    this single rule so a GREEN row is never surfaced as an alert. Accepts the
    enum or its persisted string form.
    """

    return str(level or "").strip().lower() == AlertLevel.GREEN.value


def is_unknown_alert_level(level: object) -> bool:
    """Return whether a stored alert level is UNKNOWN (unmeasurable/missing data)."""

    return str(level or "").strip().lower() == AlertLevel.UNKNOWN.value


def is_actionable_alert_level(level: object) -> bool:
    """Return whether a stored alert level is YELLOW, ORANGE, or RED."""

    return str(level or "").strip().lower() in {
        AlertLevel.YELLOW.value,
        AlertLevel.ORANGE.value,
        AlertLevel.RED.value,
    }


def is_non_actionable_alert_outcome(alert: Any) -> bool:
    """The single rule for "this alert row is a scoring outcome, not work".

    GREEN records an in-band result and UNKNOWN records missing/unmeasurable
    data; neither may become an issue, task, notification or risk item. A row
    whose level is absent is not reclassified here: callers keep their own
    lifecycle checks (e.g. retained closed records) for such rows.
    """

    if is_green_alert_level(_alert_attr_or_key(alert, "alert_level", "")):
        return True
    return alert_is_unknown_observation(alert)[0]


def forecast_output_identity(
    prediction_run_id: str,
    tenant_id: str,
    store_id: str,
    horizon_weeks: int,
    target_metric: str = "revenue",
) -> str:
    """Stable forecast output ID preserving legacy revenue identities."""
    if target_metric == OperationalDimension.REVENUE.value:
        return _stable_id(
            "forecast-output",
            prediction_run_id,
            tenant_id,
            store_id,
            f"w{horizon_weeks}",
        )
    return _stable_id(
        "forecast-output",
        prediction_run_id,
        tenant_id,
        store_id,
        f"w{horizon_weeks}",
        target_metric,
    )


def prediction_identity(
    prediction_run_id: str,
    store_id: str,
    horizon_weeks: int,
    target_metric: str = "revenue",
) -> str:
    """Stable prediction ID isolating non-revenue dimensions within a run."""
    if target_metric == OperationalDimension.REVENUE.value:
        return (
            "prediction-"
            f"{uuid5(NAMESPACE_URL, f'{prediction_run_id}:{store_id}:w{horizon_weeks}')}"
        )
    return (
        "prediction-"
        f"{uuid5(NAMESPACE_URL, f'{prediction_run_id}:{store_id}:w{horizon_weeks}:{target_metric}')}"
    )


class AlertDisposition(StrEnum):
    """The canonical alert evaluation dispositions (ODP-FR-FCT-006)."""

    TRUE_POSITIVE = "TRUE_POSITIVE"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    KNOWN_CONTEXT = "KNOWN_CONTEXT"
    UNRESOLVED = "UNRESOLVED"

    @classmethod
    def from_str(cls, value: str | AlertDisposition) -> AlertDisposition:
        if isinstance(value, cls):
            return value
        # Accept the human-facing spelling used by the API/UI while persisting
        # the enum's canonical wire value (for example, ``Known Context`` ->
        # ``KNOWN_CONTEXT``).  Keeping one representation is important because
        # precision backfill uses the disposition as its idempotency boundary.
        normalized = "_".join(str(value).strip().upper().replace("-", " ").split())
        for member in cls:
            if member.value == normalized or member.name.upper() == normalized:
                return member
        valid = ", ".join(m.name for m in cls)
        raise ForecastOpsError(f"Invalid alert disposition '{value}'. Must be one of: {valid}")


class ForecastAlertPolicyError(ForecastOpsError):
    """A forecast alert policy is missing or cannot be evaluated safely."""


@dataclass(frozen=True)
class ForecastAlertPolicyEvaluation:
    """The immutable result of evaluating one alert policy against one output."""

    alert_level: AlertLevel
    alert_reason_code: str
    quality_guard: dict[str, Any] = field(default_factory=dict)
    threshold_alert_level: AlertLevel = AlertLevel.GREEN
    observation_status: str = "observed"
    unknown_reason: str | None = None


def default_forecast_alert_policy(tenant_id: str) -> DecisionPolicy:
    """Build the explicit v1 policy record used by local/test runtimes.

    The thresholds are intentionally data in a ``DecisionPolicy`` record, not
    branches in the alert producer. Production callers should inject the
    registry-backed repository; this factory only supplies the same seeded v1
    row that the policy migration creates for a tenant.
    """

    normalized_tenant_id = str(tenant_id or "").strip()
    if not normalized_tenant_id:
        raise ForecastOpsError("tenant_id is required for the forecast alert policy")
    label = FOUR_LIGHT_POLICY_VERSION
    return DecisionPolicy(
        policy_version_id=f"{label}:{normalized_tenant_id}",
        policy_label=label,
        policy_id=FORECAST_ALERT_POLICY_ID,
        policy_version=FORECAST_ALERT_POLICY_SEMVER,
        policy_kind=FORECAST_ALERT_POLICY_KIND,
        tenant_id=normalized_tenant_id,
        effective_from=datetime(1970, 1, 1, tzinfo=UTC),
        parameters={
            "thresholds": [
                {
                    "level": "RED",
                    "input": "sitescore_gap_ratio",
                    "op": "<=",
                    "value": -0.35,
                },
                {
                    "level": "ORANGE",
                    "input": "sitescore_gap_ratio",
                    "op": "<=",
                    "value": -0.20,
                },
                {
                    "level": "YELLOW",
                    "input": "sitescore_gap_ratio",
                    "op": "<=",
                    "value": -0.10,
                },
            ],
            "data_quality_guard": {
                "max_staleness_days": 2,
                "on_violation": "SUPPRESS_HIGH_CONFIDENCE",
            },
            "operational_dimensions": {
                key: spec.to_dict() for key, spec in OPERATIONAL_DIMENSIONS.items()
            },
        },
        declared_inputs=("sitescore_gap_ratio",),
        change_reason="mechanism導入，門檻沿用既有四燈常數並納入資料品質守衛",
        rollback_policy_version=None,
        approved_by="architecture_owner",
        owner_role="ops",
    )


@dataclass(frozen=True)
class ForecastBand:
    p10: float
    p50: float
    p90: float

    def to_dict(self) -> dict[str, float]:
        return {"p10": self.p10, "p50": self.p50, "p90": self.p90}


@dataclass(frozen=True)
class ForecastEngineResult:
    """Engine-owned forecasts and immutable execution metadata."""

    bands: dict[int, ForecastBand]
    engine_name: str
    model_name: str
    model_version: str
    metadata: dict[str, Any]


class ForecastEngine(Protocol):
    """Contract implemented by optional ForecastOps engines."""

    engine_name: str
    model_name: str

    def fit_predict(self, forecast_input: ForecastInput) -> ForecastEngineResult:
        """Fit on one store history and predict all canonical horizons."""


@dataclass(frozen=True)
class StoreDayObservation:
    store_id: str
    business_date: date
    actual_revenue: float
    machine_cycles: int = 0
    site_score_baseline_p50: float | None = None
    active_intervention_ids: tuple[str, ...] = ()
    data_quality_score: float | None = None
    source_snapshot_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> StoreDayObservation:
        return cls(
            store_id=str(data["store_id"]),
            business_date=_parse_date(data.get("business_date") or data.get("date")),
            actual_revenue=float(_first_present(data, "actual_revenue", "revenue", default=0.0)),
            machine_cycles=int(_first_present(data, "machine_cycles", "cycles", default=0)),
            site_score_baseline_p50=_optional_float(
                _first_present(
                    data,
                    "site_score_baseline_p50",
                    "sitescore_baseline_p50",
                    "baseline_p50",
                    default=None,
                )
            ),
            active_intervention_ids=tuple(
                str(value) for value in data.get("active_intervention_ids", ())
            ),
            data_quality_score=_optional_bounded_float(
                _first_present(data, "data_quality_score", "data_quality", default=None)
            ),
            source_snapshot_ids=tuple(str(value) for value in data.get("source_snapshot_ids", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "business_date": self.business_date.isoformat(),
            "actual_revenue": self.actual_revenue,
            "machine_cycles": self.machine_cycles,
            "site_score_baseline_p50": self.site_score_baseline_p50,
            "active_intervention_ids": list(self.active_intervention_ids),
            "data_quality_score": self.data_quality_score,
            "source_snapshot_ids": list(self.source_snapshot_ids),
        }


@dataclass(frozen=True)
class ForecastSeries:
    tenant_id: str
    store_id: str
    observations: tuple[StoreDayObservation, ...]
    feature_version: str = FORECASTOPS_FEATURE_VERSION

    @property
    def latest(self) -> StoreDayObservation | None:
        if not self.observations:
            return None
        return self.observations[-1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "feature_version": self.feature_version,
            "points": [observation.to_dict() for observation in self.observations],
            "point_count": len(self.observations),
        }


@dataclass(frozen=True)
class ForecastInput:
    store_id: str
    observations: tuple[StoreDayObservation, ...] = ()
    tenant_id: str | None = None
    horizon_days: int = 28
    target_metric: str = "revenue"
    prediction_origin_time: datetime = field(default_factory=lambda: datetime.now(UTC))
    operational_events: tuple[
        UnitCostEvent | CustomerServiceTopicEvent | EquipmentDowntimeEvent, ...
    ] = ()

    def __post_init__(self) -> None:
        self.validate_sources()

    def validate_sources(self) -> OperationalDimensionSpec:
        """Keep revenue history and operational event sources dimension-specific.

        Called at construction (before feedback can filter observations) and at
        scoring, so mapping and typed-input callers share the same boundary.
        An empty operational input is valid missing data, not revenue history.
        """
        spec = resolve_operational_dimension(self.target_metric)
        if spec is None or spec.dimension.value != str(self.target_metric or "").strip().lower():
            raise ForecastOpsError(f"Unsupported operational dimension '{self.target_metric}'")
        if spec.dimension is OperationalDimension.REVENUE:
            if self.operational_events:
                raise ForecastOpsError("revenue inputs cannot contain operational events")
        elif self.observations:
            raise ForecastOpsError(
                f"{spec.dimension.value} inputs require same-dimension operational events; "
                "revenue/SiteScore observations are not supported"
            )
        return spec

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ForecastInput:
        store_id = str(data["store_id"])
        tenant_id = (
            str(data["tenant_id"]).strip() if data.get("tenant_id") not in {None, ""} else None
        )
        target_metric = str(data.get("target_metric") or "revenue")
        observations = tuple(
            _coerce_observation({**item, "store_id": item.get("store_id", store_id)})
            for item in data.get("observations", data.get("series", ()))
        )
        raw_events = data.get("operational_events")
        for dimension in OperationalDimension:
            if dimension is OperationalDimension.REVENUE:
                continue
            event_key = f"{dimension.value}_events"
            if data.get(event_key) is None:
                continue
            if dimension.value != target_metric.strip().lower():
                raise ForecastOpsError(
                    f"{event_key} cannot be used for target_metric {target_metric!r}"
                )
            if raw_events is not None:
                raise ForecastOpsError(
                    f"use either operational_events or {event_key}, not both"
                )
            raw_events = data[event_key]
        operational_events: tuple[
            UnitCostEvent | CustomerServiceTopicEvent | EquipmentDowntimeEvent, ...
        ] = ()
        if raw_events is not None:
            operational_events = coerce_operational_events(
                target_metric,
                raw_events,
                default_tenant_id=tenant_id,
                default_store_id=store_id,
            )
        return cls(
            store_id=store_id,
            observations=tuple(sorted(observations, key=lambda item: item.business_date)),
            tenant_id=tenant_id,
            horizon_days=int(data.get("horizon_days", 28)),
            target_metric=target_metric,
            prediction_origin_time=_parse_datetime(
                data.get("prediction_origin_time") or datetime.now(UTC)
            ),
            operational_events=operational_events,
        )


# Turning-point semantics (W31). The legacy ``turning_point_probability`` was a
# heuristic -- ``bounded(abs(delta_ratio) * 0.8)`` over the input history,
# computed before and independently of the forecast engine -- yet named like a
# calibrated probability. It is now two separate outputs that each state what
# they are: an uncalibrated heuristic index and a calibrated probability. A
# value that was not observed is ``None`` with a reason, never ``0.0``.
TURNING_POINT_HEURISTIC_INDEX = "heuristic_index"
TURNING_POINT_CALIBRATED_PROBABILITY = "calibrated_probability"
TURNING_POINT_CALIBRATED = "calibrated"
TURNING_POINT_UNCALIBRATED = "uncalibrated"
TURNING_POINT_EVENT_ID = "revenue_trajectory_reversal"
TURNING_POINT_EVENT_VERSION = "revenue-trajectory-reversal-v1"
TURNING_POINT_MIN_CHANGE_RATIO = 0.10
TURNING_POINT_HEURISTIC_METHOD = "bounded(abs((latest - first) / max(first, 1.0)) * 0.8)"
TURNING_POINT_AS_OF_SOURCE = "prediction_origin_time"
TURNING_POINT_NO_OBSERVATIONS = "no_revenue_observations"
TURNING_POINT_INSUFFICIENT_HISTORY = "insufficient_history_for_change"
TURNING_POINT_NOT_APPLICABLE = "not_applicable_to_observed_window_output"
TURNING_POINT_NO_CALIBRATED_MODEL = "no_calibrated_turning_point_model"
TURNING_POINT_LEGACY_UNRECORDED = "legacy_output_without_turning_point_semantics"
TURNING_POINT_HEURISTIC_LIMITATIONS = (
    "heuristic index; not fitted or calibrated against matured event labels",
    "no reliability evidence; must not be read as a probability",
    "computed from input revenue history only; independent of the forecast engine",
)
TURNING_POINT_CALIBRATION_EVIDENCE_KEYS = (
    "calibration_dataset_id",
    "calibration_method",
    "reliability_metric",
    "reliability_value",
    "label_matured_through",
)


def _matured_by(value: Any, as_of: datetime) -> bool:
    """``value`` is a recorded, timezone-aware label maturity time at or before ``as_of``."""

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return False
    return isinstance(value, datetime) and value.utcoffset() is not None and value <= as_of


def turning_point_event_definition(horizon_days: int) -> dict[str, Any]:
    """The event a turning-point output refers to, for one forecast horizon."""

    return {
        "event_id": TURNING_POINT_EVENT_ID,
        "event_version": TURNING_POINT_EVENT_VERSION,
        "target_metric": OperationalDimension.REVENUE.value,
        "horizon_days": horizon_days,
        "direction": "against_current_trajectory",
        "min_change_ratio": TURNING_POINT_MIN_CHANGE_RATIO,
        "description": (
            "mean daily revenue over [prediction_origin_time, prediction_origin_time + "
            "horizon_days) moves against the trajectory class at origin by at least "
            "min_change_ratio of the trailing 7-day mean daily revenue"
        ),
    }


@dataclass(frozen=True)
class ForecastOutputBinding:
    """The one output version that probabilities, bands, engine, model and data share."""

    forecast_output_id: str
    prediction_run_id: str
    target_metric: str
    horizon_days: int
    engine_name: str
    model_name: str
    model_version: str
    feature_version: str
    training_dataset_snapshot_id: str | None
    input_dataset_fingerprint: str
    prediction_origin_time: datetime

    @classmethod
    def for_output(
        cls,
        *,
        forecast_output_id: str,
        prediction_run_id: str,
        target_metric: str,
        horizon_days: int,
        engine_name: str,
        model_name: str,
        model_version: str,
        feature_version: str,
        model_metadata: Mapping[str, Any],
        source_snapshot_ids: Iterable[str],
        prediction_origin_time: datetime,
    ) -> ForecastOutputBinding:
        training_dataset = model_metadata.get("dataset_snapshot_id")
        return cls(
            forecast_output_id=forecast_output_id,
            prediction_run_id=prediction_run_id,
            target_metric=target_metric,
            horizon_days=horizon_days,
            engine_name=engine_name,
            model_name=model_name,
            model_version=model_version,
            feature_version=feature_version,
            training_dataset_snapshot_id=(
                training_dataset if isinstance(training_dataset, str) and training_dataset else None
            ),
            input_dataset_fingerprint=_stable_id(
                "forecast-input-dataset", *sorted(set(source_snapshot_ids))
            ),
            prediction_origin_time=_utc_datetime(prediction_origin_time),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "forecast_output_id": self.forecast_output_id,
            "prediction_run_id": self.prediction_run_id,
            "target_metric": self.target_metric,
            "horizon_days": self.horizon_days,
            "engine_name": self.engine_name,
            "model_name": self.model_name,
            "model_version": self.model_version,
            "feature_version": self.feature_version,
            "training_dataset_snapshot_id": self.training_dataset_snapshot_id,
            "input_dataset_fingerprint": self.input_dataset_fingerprint,
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
        }


@dataclass(frozen=True)
class TurningPointOutput:
    """One turning-point output that states its own kind and calibration.

    ``output_kind`` is either an uncalibrated heuristic index or a calibrated
    probability; a heuristic can never claim calibration, and a probability
    without calibration evidence cannot carry a value. ``value is None`` iff
    ``unobserved_reason`` is set, so "not observed" never reads as zero.
    """

    output_kind: str
    value: float | None
    calibration_status: str
    unobserved_reason: str | None
    event_definition: dict[str, Any]
    label_maturity_window_days: int
    label_matures_at: datetime
    denominator: dict[str, Any]
    calibration_limitations: tuple[str, ...]
    as_of: datetime
    as_of_source: str
    binding: ForecastOutputBinding
    method: str | None = None
    calibration_evidence: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.output_kind not in (
            TURNING_POINT_HEURISTIC_INDEX,
            TURNING_POINT_CALIBRATED_PROBABILITY,
        ):
            raise ForecastOpsError(f"unsupported turning point output kind {self.output_kind!r}")
        if self.calibration_status not in (TURNING_POINT_CALIBRATED, TURNING_POINT_UNCALIBRATED):
            raise ForecastOpsError(
                f"unsupported turning point calibration status {self.calibration_status!r}"
            )
        if (self.value is None) == (self.unobserved_reason is None):
            raise ForecastOpsError(
                "turning point output needs a value or an unobserved_reason, not both or neither"
            )
        if self.value is not None and (
            type(self.value) not in (int, float)
            or not math.isfinite(self.value)
            or not 0.0 <= self.value <= 1.0
        ):
            raise ForecastOpsError("turning point value must be a finite number in [0, 1]")
        if (
            self.output_kind == TURNING_POINT_HEURISTIC_INDEX
            and self.calibration_status != TURNING_POINT_UNCALIBRATED
        ):
            raise ForecastOpsError("a heuristic turning point index cannot be calibrated")
        if self.calibration_status == TURNING_POINT_CALIBRATED:
            evidence = self.calibration_evidence or {}
            if any(
                evidence.get(key) in (None, "") for key in TURNING_POINT_CALIBRATION_EVIDENCE_KEYS
            ) or not (
                type(self.denominator.get("value")) is int and self.denominator["value"] > 0
            ):
                raise ForecastOpsError(
                    "a calibrated turning point probability requires calibration evidence "
                    "and a positive matured-label sample count"
                )
            if not _matured_by(evidence["label_matured_through"], self.as_of):
                raise ForecastOpsError(
                    "a calibrated turning point probability requires calibration labels whose "
                    "maturity window closed by the prediction origin"
                )
        else:
            if (
                self.output_kind == TURNING_POINT_CALIBRATED_PROBABILITY
                and self.value is not None
            ):
                raise ForecastOpsError(
                    "an uncalibrated turning point output cannot be published as a probability"
                )
            if not self.calibration_limitations:
                raise ForecastOpsError(
                    "an uncalibrated turning point output must state its limitations"
                )
        if self.event_definition.get("event_version") != TURNING_POINT_EVENT_VERSION:
            raise ForecastOpsError("turning point output has no supported event definition")
        if (
            self.label_maturity_window_days != self.event_definition.get("horizon_days")
            or self.label_maturity_window_days != self.binding.horizon_days
        ):
            raise ForecastOpsError("turning point label window must equal the forecast horizon")
        if self.as_of != self.binding.prediction_origin_time:
            raise ForecastOpsError("turning point as_of must be the bound prediction origin")
        if self.label_matures_at != self.as_of + timedelta(days=self.label_maturity_window_days):
            raise ForecastOpsError("turning point label maturity must close the event window")

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_kind": self.output_kind,
            "value": self.value,
            "calibration_status": self.calibration_status,
            "unobserved_reason": self.unobserved_reason,
            "method": self.method,
            "event_definition": dict(self.event_definition),
            "label_maturity_window_days": self.label_maturity_window_days,
            "label_matures_at": self.label_matures_at.isoformat(),
            "denominator": dict(self.denominator),
            "calibration_limitations": list(self.calibration_limitations),
            "calibration_evidence": (
                dict(self.calibration_evidence) if self.calibration_evidence is not None else None
            ),
            "as_of": self.as_of.isoformat(),
            "as_of_source": self.as_of_source,
            "forecast_output_binding": self.binding.to_dict(),
        }


def build_turning_point_outputs(
    binding: ForecastOutputBinding,
    *,
    observations: Sequence[StoreDayObservation] = (),
    index_unobserved_reason: str | None = None,
    calibrated_unobserved_reason: str = TURNING_POINT_NO_CALIBRATED_MODEL,
) -> tuple[TurningPointOutput, TurningPointOutput]:
    """The heuristic index and calibrated probability bound to one output.

    No registered ForecastOps engine produces a calibrated turning-point model
    today, so the calibrated probability is always unobserved with a reason.
    """

    as_of = binding.prediction_origin_time
    window = binding.horizon_days
    common: dict[str, Any] = {
        "event_definition": turning_point_event_definition(window),
        "label_maturity_window_days": window,
        "label_matures_at": as_of + timedelta(days=window),
        "as_of": as_of,
        "as_of_source": TURNING_POINT_AS_OF_SOURCE,
        "binding": binding,
    }
    index_value: float | None = None
    denominator: dict[str, Any] = {
        "kind": "first_observation_revenue",
        "value": None,
        "floor": 1.0,
        "observation_count": len(observations),
        "history_start": observations[0].business_date.isoformat() if observations else None,
        "history_end": observations[-1].business_date.isoformat() if observations else None,
    }
    if index_unobserved_reason is None:
        if not observations:
            index_unobserved_reason = TURNING_POINT_NO_OBSERVATIONS
        elif len(observations) < 2:
            index_unobserved_reason = TURNING_POINT_INSUFFICIENT_HISTORY
        else:
            first = float(observations[0].actual_revenue)
            latest = float(observations[-1].actual_revenue)
            denominator["value"] = max(first, 1.0)
            index_value = round(_bounded(abs((latest - first) / max(first, 1.0)) * 0.8), 4)
    index = TurningPointOutput(
        output_kind=TURNING_POINT_HEURISTIC_INDEX,
        value=index_value,
        calibration_status=TURNING_POINT_UNCALIBRATED,
        unobserved_reason=None if index_value is not None else index_unobserved_reason,
        denominator=denominator,
        calibration_limitations=TURNING_POINT_HEURISTIC_LIMITATIONS,
        method=TURNING_POINT_HEURISTIC_METHOD,
        **common,
    )
    calibrated = TurningPointOutput(
        output_kind=TURNING_POINT_CALIBRATED_PROBABILITY,
        value=None,
        calibration_status=TURNING_POINT_UNCALIBRATED,
        unobserved_reason=calibrated_unobserved_reason,
        denominator={"kind": "matured_label_sample_count", "value": None},
        calibration_limitations=(
            "no calibrated turning point model is bound to this engine/model version",
        ),
        **common,
    )
    return index, calibrated


@dataclass(frozen=True)
class ForecastOutput:
    forecast_output_id: str
    tenant_id: str
    store_id: str
    prediction_run_id: str
    horizon_days: int
    target_metric: str
    p10: float
    p50: float
    p90: float
    w4: ForecastBand
    w8: ForecastBand
    w12: ForecastBand
    w24: ForecastBand
    trajectory_class: str
    turning_point_index: TurningPointOutput
    turning_point_calibrated_probability: TurningPointOutput
    sitescore_gap_ratio: float
    actual_revenue: float
    sitescore_baseline_p50: float | None
    model_version: str
    feature_version: str
    policy_version: str
    prediction_origin_time: datetime
    scored_at: datetime
    source_snapshot_ids: tuple[str, ...] = ()
    forecast_version: int = 1
    engine_name: str = "baseline"
    model_name: str = "trailing_average"
    model_metadata: dict[str, Any] = field(default_factory=dict)
    data_staleness_days: int | None = None
    data_quality_score: float | None = None
    observation_count: int | None = None
    source_event_ids: tuple[str, ...] = ()
    metric_numerator: float | None = None
    metric_denominator: float | None = None
    metric_value: float | None = None
    data_provenance: str | None = None
    calculation_details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        binding = self.output_binding
        for name, kind in (
            ("turning_point_index", TURNING_POINT_HEURISTIC_INDEX),
            ("turning_point_calibrated_probability", TURNING_POINT_CALIBRATED_PROBABILITY),
        ):
            output = getattr(self, name)
            if not isinstance(output, TurningPointOutput) or output.output_kind != kind:
                raise ForecastOpsError(f"{name} must be a {kind} turning point output")
            if output.binding != binding:
                raise ForecastOpsError(
                    f"{name} is bound to a different forecast output version than its "
                    "bands, engine, model and dataset"
                )

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Reload outputs persisted before the turning-point split.

        Those pickles hold only the heuristic under ``turning_point_probability``
        with no event, window, denominator or calibration record. The value is
        dropped, not reinterpreted: both outputs reload as unobserved.
        """

        restored = dict(state)
        if "turning_point_index" not in restored:
            restored.pop("turning_point_probability", None)
            restored.setdefault("model_metadata", {})
            self.__dict__.update(restored)
            index, calibrated = build_turning_point_outputs(
                self.output_binding,
                index_unobserved_reason=TURNING_POINT_LEGACY_UNRECORDED,
                calibrated_unobserved_reason=TURNING_POINT_LEGACY_UNRECORDED,
            )
            restored["turning_point_index"] = index
            restored["turning_point_calibrated_probability"] = calibrated
        self.__dict__.update(restored)

    @property
    def output_binding(self) -> ForecastOutputBinding:
        return ForecastOutputBinding.for_output(
            forecast_output_id=self.forecast_output_id,
            prediction_run_id=self.prediction_run_id,
            target_metric=self.target_metric,
            horizon_days=self.horizon_days,
            engine_name=self.engine_name,
            model_name=self.model_name,
            model_version=self.model_version,
            feature_version=self.feature_version,
            model_metadata=self.model_metadata,
            source_snapshot_ids=self.source_snapshot_ids,
            prediction_origin_time=self.prediction_origin_time,
        )

    def with_version(self, *, forecast_version: int, forecast_output_id: str) -> ForecastOutput:
        return ForecastOutput(
            **{
                **self.__dict__,
                "forecast_version": forecast_version,
                "forecast_output_id": forecast_output_id,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        forecast_bands = {
            "w4": self.w4.to_dict(),
            "w8": self.w8.to_dict(),
            "w12": self.w12.to_dict(),
            "w24": self.w24.to_dict(),
        }
        return {
            "forecast_output_id": self.forecast_output_id,
            "forecast_version": self.forecast_version,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "prediction_run_id": self.prediction_run_id,
            "horizon_days": self.horizon_days,
            "target_metric": self.target_metric,
            "p10": self.p10,
            "p50": self.p50,
            "p90": self.p90,
            "w4": forecast_bands["w4"],
            "w8": forecast_bands["w8"],
            "w12": forecast_bands["w12"],
            "w24": forecast_bands["w24"],
            "forecast_bands": forecast_bands,
            "trajectory_class": self.trajectory_class,
            "turning_point_index": self.turning_point_index.to_dict(),
            "turning_point_calibrated_probability": (
                self.turning_point_calibrated_probability.to_dict()
            ),
            "output_binding": self.output_binding.to_dict(),
            "sitescore_gap_ratio": self.sitescore_gap_ratio,
            "actual_revenue": self.actual_revenue,
            "sitescore_baseline_p50": self.sitescore_baseline_p50,
            "model_version": self.model_version,
            "engine_name": self.engine_name,
            "model_name": self.model_name,
            "model_metadata": dict(self.model_metadata),
            "feature_version": self.feature_version,
            "policy_version": self.policy_version,
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
            "scored_at": self.scored_at.isoformat(),
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "source_event_ids": list(self.source_event_ids),
            "metric_numerator": self.metric_numerator,
            "metric_denominator": self.metric_denominator,
            "metric_value": self.metric_value,
            "data_provenance": self.data_provenance,
            "calculation_details": dict(self.calculation_details),
            "data_staleness_days": self.data_staleness_days,
            "data_quality_score": self.data_quality_score,
        }

    def observed_window_view(self) -> dict[str, Any] | None:
        """This output read as the one event window it observed, else ``None``.

        An event-rule output keeps its value in the NOT NULL band columns for
        storage only. Every reader that exposes it outside StoreOps uses this
        view instead of P10/P50/P90, so an observation is never presented as a
        forecast quantile. Revenue forecasts return ``None``.
        """

        details = self.calculation_details if isinstance(self.calculation_details, dict) else {}
        if details.get("value_kind") != OBSERVED_WINDOW_VALUE_KIND:
            return None
        spec = resolve_operational_dimension(self.target_metric)
        unknown_reason = details.get("unknown_reason")
        return {
            "value_kind": OBSERVED_WINDOW_VALUE_KIND,
            "target_metric": self.target_metric,
            "window": details.get("window"),
            "window_start": details.get("window_start"),
            "window_end": details.get("window_end"),
            "metric_value": None if unknown_reason else self.metric_value,
            "metric_value_unit": spec.metric_value_unit if spec else None,
            "metric_numerator": self.metric_numerator,
            "numerator_unit": spec.numerator_unit if spec else None,
            "metric_denominator": self.metric_denominator,
            "denominator_unit": spec.denominator_unit if spec else None,
            "unknown_reason": unknown_reason,
            "source_event_ids": list(self.source_event_ids),
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "data_provenance": self.data_provenance,
            "model_trained": False,
        }


def latest_forecast_per_store_dimension(
    forecasts: Iterable[ForecastOutput],
) -> list[ForecastOutput]:
    """The highest version of each (store, dimension), in first-seen order.

    Versions are numbered per store and dimension, so one store's revenue
    forecast and its event observations are each current at the same time.
    """

    latest: dict[tuple[str, str], ForecastOutput] = {}
    for forecast in forecasts:
        key = (forecast.store_id, forecast.target_metric)
        current = latest.get(key)
        if current is None or forecast.forecast_version > current.forecast_version:
            latest[key] = forecast
    return list(latest.values())


def _evaluate_metric_value(
    *,
    spec: OperationalDimensionSpec,
    metric_value: float,
    thresholds: Mapping[AlertLevel, float],
    guard: tuple[int, str] | None,
    staleness_days: int | None,
    max_staleness_override: int | None = None,
    policy_version_id: str,
) -> ForecastAlertPolicyEvaluation:
    if not math.isfinite(metric_value):
        raise ForecastAlertPolicyError(
            f"policy {policy_version_id!r} cannot evaluate a non-finite metric value for {spec.dimension.value}"
        )
    if spec.operator == "<=":
        if metric_value <= thresholds[AlertLevel.RED]:
            threshold_level = AlertLevel.RED
        elif metric_value <= thresholds[AlertLevel.ORANGE]:
            threshold_level = AlertLevel.ORANGE
        elif metric_value <= thresholds[AlertLevel.YELLOW]:
            threshold_level = AlertLevel.YELLOW
        else:
            threshold_level = AlertLevel.GREEN
    elif spec.operator == ">=":
        if metric_value >= thresholds[AlertLevel.RED]:
            threshold_level = AlertLevel.RED
        elif metric_value >= thresholds[AlertLevel.ORANGE]:
            threshold_level = AlertLevel.ORANGE
        elif metric_value >= thresholds[AlertLevel.YELLOW]:
            threshold_level = AlertLevel.YELLOW
        else:
            threshold_level = AlertLevel.GREEN
    else:
        raise ForecastAlertPolicyError(
            f"policy {policy_version_id!r} uses unsupported operator {spec.operator!r}"
        )

    guard_evidence: dict[str, Any] = {}
    level = threshold_level
    reason = spec.alert_reason_code if threshold_level is not AlertLevel.GREEN else "within_expected_band"
    if guard is not None:
        base_max_staleness, action = guard
        max_staleness_days = (
            max_staleness_override if max_staleness_override is not None else base_max_staleness
        )
        violated = staleness_days is None or staleness_days > max_staleness_days
        guard_evidence = {
            "max_staleness_days": max_staleness_days,
            "staleness_days": staleness_days,
            "violated": violated,
            "on_violation": action,
        }
        if violated and action == "SUPPRESS_HIGH_CONFIDENCE" and threshold_level is AlertLevel.RED:
            # Red is the high-confidence/high-severity branch. Preserve the
            # signal as orange while making the quality limitation explicit.
            level = AlertLevel.ORANGE
            reason = "data_quality_stale"
        elif violated and action == "SUPPRESS_ALERT":
            level = AlertLevel.GREEN
            reason = "data_quality_stale"

    return ForecastAlertPolicyEvaluation(
        alert_level=level,
        alert_reason_code=reason,
        quality_guard=guard_evidence,
        threshold_alert_level=threshold_level,
        observation_status="observed",
        unknown_reason=None,
    )


def evaluate_forecast_alert_policy(
    policy: DecisionPolicy,
    output: ForecastOutput,
) -> ForecastAlertPolicyEvaluation:
    """Evaluate a versioned four-light policy without any threshold fallback.

    The policy's threshold rows are the only source of alert levels. The data
    quality guard is evaluated inside this policy evaluator so a stale series
    cannot be treated as a high-confidence red alert by a separate caller-side
    branch. Missing observations or zero/missing denominators return UNKNOWN
    rather than GREEN.
    """

    if policy.policy_kind != FORECAST_ALERT_POLICY_KIND:
        raise ForecastAlertPolicyError(
            f"cannot evaluate policy kind {policy.policy_kind!r} as a forecast alert policy"
        )
    spec = resolve_operational_dimension(output.target_metric)
    if spec is None or spec.dimension.value != str(output.target_metric or "").strip().lower():
        raise ForecastAlertPolicyError(
            f"unsupported operational dimension {output.target_metric!r}"
        )

    thresholds, max_staleness_override = _policy_dimension_rules(policy, spec)

    guard = _policy_quality_guard(policy)

    if output.observation_count == 0:
        return ForecastAlertPolicyEvaluation(
            alert_level=AlertLevel.UNKNOWN,
            alert_reason_code="missing_data",
            quality_guard={},
            threshold_alert_level=AlertLevel.UNKNOWN,
            observation_status="unknown",
            unknown_reason="missing_data",
        )
    explicit_unknown = output.calculation_details.get("unknown_reason")
    if isinstance(explicit_unknown, str) and explicit_unknown in _UNKNOWN_REASON_CODES:
        return ForecastAlertPolicyEvaluation(
            alert_level=AlertLevel.UNKNOWN,
            alert_reason_code=explicit_unknown,
            quality_guard={},
            threshold_alert_level=AlertLevel.UNKNOWN,
            observation_status="unknown",
            unknown_reason=explicit_unknown,
        )
    if output.sitescore_baseline_p50 is None:
        unknown_reason = (
            "missing_baseline"
            if spec.dimension in {OperationalDimension.REVENUE, OperationalDimension.UNIT_COST}
            else "missing_data"
        )
        return ForecastAlertPolicyEvaluation(
            alert_level=AlertLevel.UNKNOWN,
            alert_reason_code=unknown_reason,
            quality_guard={},
            threshold_alert_level=AlertLevel.UNKNOWN,
            observation_status="unknown",
            unknown_reason=unknown_reason,
        )
    if not math.isfinite(output.sitescore_baseline_p50):
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} cannot evaluate a non-finite denominator"
        )
    if output.sitescore_baseline_p50 <= 0:
        return ForecastAlertPolicyEvaluation(
            alert_level=AlertLevel.UNKNOWN,
            alert_reason_code="zero_denominator",
            quality_guard={},
            threshold_alert_level=AlertLevel.UNKNOWN,
            observation_status="unknown",
            unknown_reason="zero_denominator",
        )

    evaluated_value = (
        output.metric_value if output.metric_value is not None else output.sitescore_gap_ratio
    )
    return _evaluate_metric_value(
        spec=spec,
        metric_value=evaluated_value,
        thresholds=thresholds,
        guard=guard,
        staleness_days=output.data_staleness_days,
        max_staleness_override=max_staleness_override,
        policy_version_id=policy.policy_version_id,
    )


def _policy_dimension_rules(
    policy: DecisionPolicy,
    spec: OperationalDimensionSpec,
) -> tuple[dict[AlertLevel, float], int | None]:
    """Read one dimension's thresholds from a policy, refusing any gap."""

    if spec.dimension is OperationalDimension.REVENUE:
        if not policy.reads("sitescore_gap_ratio"):
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} does not declare sitescore_gap_ratio"
            )
        return _policy_thresholds(policy), None
    return _policy_dimension_thresholds(policy, spec.dimension.value)


def require_forecast_alert_policy_coverage(
    policy: DecisionPolicy,
    target_metrics: Iterable[str],
) -> None:
    """Refuse a batch whose policy cannot evaluate every requested dimension.

    Uses the same threshold and quality-guard readers as
    ``evaluate_forecast_alert_policy`` so a batch is rejected before any
    scoring or write instead of failing at its first uncovered dimension.
    No threshold is defaulted.
    """

    if policy.policy_kind != FORECAST_ALERT_POLICY_KIND:
        raise ForecastAlertPolicyError(
            f"cannot evaluate policy kind {policy.policy_kind!r} as a forecast alert policy"
        )
    for target_metric in sorted({str(item or "").strip().lower() for item in target_metrics}):
        spec = resolve_operational_dimension(target_metric)
        if spec is None or spec.dimension.value != target_metric:
            raise ForecastAlertPolicyError(
                f"unsupported operational dimension {target_metric!r}"
            )
        _policy_dimension_rules(policy, spec)
    _policy_quality_guard(policy)


def _policy_dimension_thresholds(
    policy: DecisionPolicy,
    dimension_key: str,
) -> tuple[dict[AlertLevel, float], int | None]:
    spec = OPERATIONAL_DIMENSIONS.get(dimension_key)
    if spec is None:
        raise ForecastAlertPolicyError(f"unsupported operational dimension {dimension_key!r}")
    dimensions_cfg = policy.parameters.get("operational_dimensions")
    if not isinstance(dimensions_cfg, Mapping):
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} has no operational_dimensions configuration"
        )
    entry = dimensions_cfg.get(dimension_key)
    if not isinstance(entry, Mapping):
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} is missing operational dimension {dimension_key!r}"
        )
    raw_thresholds = entry.get("thresholds")
    entries: list[tuple[str, Any]] = []
    if isinstance(raw_thresholds, Mapping):
        entries = [(str(level), value) for level, value in raw_thresholds.items()]
    elif isinstance(raw_thresholds, Sequence) and not isinstance(raw_thresholds, (str, bytes)):
        entries = [
            (str(item.get("level", "")), item)
            for item in raw_thresholds
            if isinstance(item, Mapping)
        ]
    else:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has no valid thresholds"
        )

    thresholds: dict[AlertLevel, float] = {}
    for raw_level, raw_entry in entries:
        try:
            level = AlertLevel(str(raw_level).strip().lower())
        except ValueError as exc:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} contains an invalid alert level"
            ) from exc
        if level is AlertLevel.GREEN:
            raise ForecastAlertPolicyError("forecast alert policy thresholds cannot define GREEN")
        if level is AlertLevel.UNKNOWN:
            raise ForecastAlertPolicyError("forecast alert policy thresholds cannot define UNKNOWN")
        operator = spec.operator
        value = raw_entry
        if isinstance(raw_entry, Mapping):
            operator = str(raw_entry.get("op") or spec.operator).strip()
            value = raw_entry.get("value")
        if operator != spec.operator:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} only supports {spec.operator!r} thresholds"
            )
        try:
            numeric_value = float(value)
        except (TypeError, ValueError) as exc:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has a non-numeric threshold"
            ) from exc
        if not math.isfinite(numeric_value):
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has a non-finite threshold"
            )
        if level in thresholds:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} defines {level.value} more than once"
            )
        thresholds[level] = numeric_value

    missing = [
        level.value
        for level in (AlertLevel.RED, AlertLevel.ORANGE, AlertLevel.YELLOW)
        if level not in thresholds
    ]
    if missing:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} dimension {dimension_key!r} is missing thresholds: {', '.join(missing)}"
        )
    if spec.operator == "<=":
        ordered = thresholds[AlertLevel.RED] <= thresholds[AlertLevel.ORANGE] <= thresholds[AlertLevel.YELLOW]
    else:
        ordered = thresholds[AlertLevel.RED] >= thresholds[AlertLevel.ORANGE] >= thresholds[AlertLevel.YELLOW]
    if not ordered:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} dimension {dimension_key!r} thresholds are not ordered from red to yellow"
        )

    max_staleness_override: int | None = None
    raw_max_staleness = entry.get("max_staleness_days")
    if raw_max_staleness is not None:
        if isinstance(raw_max_staleness, bool):
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has an invalid max_staleness_days"
            )
        try:
            max_staleness_override = int(raw_max_staleness)
        except (TypeError, ValueError) as exc:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has an invalid max_staleness_days"
            ) from exc
        if max_staleness_override < 0:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} dimension {dimension_key!r} has an invalid max_staleness_days"
            )
    return thresholds, max_staleness_override


def _policy_thresholds(policy: DecisionPolicy) -> dict[AlertLevel, float]:
    raw_thresholds = policy.parameters.get("thresholds")
    entries: list[tuple[str, Any]] = []
    if isinstance(raw_thresholds, Mapping):
        entries = [(str(level), value) for level, value in raw_thresholds.items()]
    elif isinstance(raw_thresholds, Sequence) and not isinstance(raw_thresholds, (str, bytes)):
        entries = [
            (str(item.get("level", "")), item)
            for item in raw_thresholds
            if isinstance(item, Mapping)
        ]
    else:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} has no valid thresholds"
        )

    thresholds: dict[AlertLevel, float] = {}
    for raw_level, raw_entry in entries:
        try:
            level = AlertLevel(str(raw_level).strip().lower())
        except ValueError as exc:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} contains an invalid alert level"
            ) from exc
        if level is AlertLevel.GREEN:
            raise ForecastAlertPolicyError("forecast alert policy thresholds cannot define GREEN")
        if level is AlertLevel.UNKNOWN:
            raise ForecastAlertPolicyError("forecast alert policy thresholds cannot define UNKNOWN")

        input_name = "sitescore_gap_ratio"
        operator = "<="
        value = raw_entry
        if isinstance(raw_entry, Mapping):
            input_name = str(raw_entry.get("input") or "sitescore_gap_ratio").strip()
            operator = str(raw_entry.get("op") or "<=").strip()
            value = raw_entry.get("value")
        if input_name != "sitescore_gap_ratio" or not policy.reads(input_name):
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} threshold reads an undeclared input"
            )
        if operator != "<=":
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} only supports '<=' thresholds"
            )
        try:
            numeric_value = float(value)
        except (TypeError, ValueError) as exc:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} has a non-numeric threshold"
            ) from exc
        if not math.isfinite(numeric_value):
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} has a non-finite threshold"
            )
        if level in thresholds:
            raise ForecastAlertPolicyError(
                f"policy {policy.policy_version_id!r} defines {level.value} more than once"
            )
        thresholds[level] = numeric_value

    missing = [level.value for level in (AlertLevel.RED, AlertLevel.ORANGE, AlertLevel.YELLOW) if level not in thresholds]
    if missing:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} is missing thresholds: {', '.join(missing)}"
        )
    if not (
        thresholds[AlertLevel.RED]
        <= thresholds[AlertLevel.ORANGE]
        <= thresholds[AlertLevel.YELLOW]
    ):
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} thresholds are not ordered from red to yellow"
        )
    return thresholds


def _policy_quality_guard(policy: DecisionPolicy) -> tuple[int, str] | None:
    raw_guard = policy.parameters.get("data_quality_guard")
    if raw_guard is None:
        return None
    if not isinstance(raw_guard, Mapping):
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} has an invalid data quality guard"
        )
    try:
        max_staleness_days = int(raw_guard["max_staleness_days"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} has an invalid max_staleness_days"
        ) from exc
    action = str(raw_guard.get("on_violation") or "").strip().upper()
    if max_staleness_days < 0 or action not in {"SUPPRESS_HIGH_CONFIDENCE", "SUPPRESS_ALERT"}:
        raise ForecastAlertPolicyError(
            f"policy {policy.policy_version_id!r} has an invalid data quality guard action"
        )
    return max_staleness_days, action


@dataclass(frozen=True)
class Alert:
    alert_id: str
    tenant_id: str
    store_id: str
    alert_level: AlertLevel
    alert_reason_code: str
    evidence_json: dict[str, Any]
    opened_at: datetime
    # ``policy_version`` is the stable cross-tenant policy label used by the
    # existing ForecastOps API (for example ``four-light-policy-v1``). The
    # tenant-bound registry key is also retained in evidence_json as
    # ``policy_version_id`` for consumers that read the evidence envelope.
    policy_id: str
    policy_version: str
    policy_version_id: str | None = None
    status: str = "open"
    closed_at: datetime | None = None
    acknowledged_by: str | None = None
    acknowledged_at: datetime | None = None
    acknowledgement_note: str | None = None
    disposition: str | None = None
    disposition_set_by: str | None = None
    disposition_set_at: datetime | None = None
    deterioration_confirmed_at: datetime | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Alert:
        """Build an alert from its serialized API/document representation.

        ``to_dict`` includes the derived ``lead_time_days`` field, so passing
        that payload directly to the dataclass constructor is not a valid
        round-trip.  Keep deserialization here so batch jobs can accept both
        domain alerts and durable/API mappings without silently dropping the
        alert evaluation fields.
        """

        def optional_datetime(value: Any) -> datetime | None:
            if value is None or value == "":
                return None
            return _parse_datetime(value)

        raw_level = data["alert_level"]
        alert_level = (
            raw_level
            if isinstance(raw_level, AlertLevel)
            else AlertLevel(str(raw_level).strip().lower())
        )
        raw_policy_version_id = data.get("policy_version_id")
        return cls(
            alert_id=str(data["alert_id"]),
            tenant_id=str(data["tenant_id"]),
            store_id=str(data["store_id"]),
            alert_level=alert_level,
            alert_reason_code=str(data.get("alert_reason_code") or ""),
            evidence_json=dict(data.get("evidence_json") or {}),
            opened_at=_parse_datetime(data["opened_at"]),
            policy_id=str(data.get("policy_id") or ""),
            policy_version=str(data.get("policy_version") or ""),
            policy_version_id=(
                str(raw_policy_version_id) if raw_policy_version_id is not None else None
            ),
            status=str(data.get("status") or "open"),
            closed_at=optional_datetime(data.get("closed_at")),
            acknowledged_by=(
                str(data["acknowledged_by"])
                if data.get("acknowledged_by") is not None
                else None
            ),
            acknowledged_at=optional_datetime(data.get("acknowledged_at")),
            acknowledgement_note=(
                str(data["acknowledgement_note"])
                if data.get("acknowledgement_note") is not None
                else None
            ),
            disposition=(
                data["disposition"].value
                if isinstance(data.get("disposition"), AlertDisposition)
                else (
                    cls._normalize_disposition(data["disposition"])
                    if data.get("disposition") is not None
                    else None
                )
            ),
            disposition_set_by=(
                str(data["disposition_set_by"])
                if data.get("disposition_set_by") is not None
                else None
            ),
            disposition_set_at=optional_datetime(data.get("disposition_set_at")),
            deterioration_confirmed_at=optional_datetime(
                data.get("deterioration_confirmed_at")
            ),
        )

    @staticmethod
    def _normalize_disposition(value: Any) -> str:
        """Normalize known dispositions without breaking legacy free-form rows."""
        try:
            return AlertDisposition.from_str(value).value
        except ForecastOpsError:
            # Older API rows allowed free-form text.  Keep those rows readable
            # for migration/metrics while all new manual writes are validated
            # by ``close_with_disposition`` and ``ForecastFeedback.create``.
            return str(value).strip()

    @property
    def lead_time_days(self) -> int | None:
        """Advance warning lead time in days.

        Defined as deterioration_confirmed_at - opened_at, and only valid
        when disposition is TRUE_POSITIVE (ODP-FR-FCT-006).
        """
        if self.disposition is None or self.deterioration_confirmed_at is None:
            return None
        try:
            disp = (
                self.disposition
                if isinstance(self.disposition, AlertDisposition)
                else AlertDisposition.from_str(self.disposition)
            )
        except Exception:
            return None
        if disp is not AlertDisposition.TRUE_POSITIVE:
            return None
        det_date = (
            self.deterioration_confirmed_at.date()
            if isinstance(self.deterioration_confirmed_at, datetime)
            else self.deterioration_confirmed_at
        )
        open_date = (
            self.opened_at.date()
            if isinstance(self.opened_at, datetime)
            else self.opened_at
        )
        lead_time = (det_date - open_date).days
        return lead_time if lead_time >= 0 else None

    def acknowledge(self, *, actor: str, note: str | None = None, now: datetime) -> Alert:
        """Return an acknowledged copy of this alert.

        Acknowledgement is a persisted human action: an alert can only be
        acknowledged once, and a closed alert can no longer be acknowledged.
        """

        if not actor or not actor.strip():
            raise ForecastOpsError("alert acknowledgement requires an actor")
        if self.status == "acknowledged":
            raise ForecastOpsError(f"alert {self.alert_id} is already acknowledged")
        if self.status == "closed":
            raise ForecastOpsError(f"alert {self.alert_id} is closed and cannot be acknowledged")
        return replace(
            self,
            status="acknowledged",
            acknowledged_by=actor,
            acknowledged_at=now,
            acknowledgement_note=note,
        )

    def close_with_disposition(
        self,
        *,
        disposition: str | AlertDisposition,
        actor: str,
        now: datetime,
        note: str | None = None,
        deterioration_confirmed_at: datetime | None = None,
    ) -> Alert:
        """Return a closed copy of this alert with recorded disposition."""
        if not disposition or not str(disposition).strip():
            raise ForecastOpsError("alert disposition requires a disposition value")
        if not actor or not actor.strip():
            raise ForecastOpsError("alert disposition requires an actor")
        disp_val = AlertDisposition.from_str(disposition).value
        return replace(
            self,
            status="closed",
            closed_at=now,
            disposition=disp_val,
            disposition_set_by=actor.strip(),
            disposition_set_at=now,
            acknowledgement_note=note or self.acknowledgement_note,
            deterioration_confirmed_at=(
                deterioration_confirmed_at
                if deterioration_confirmed_at is not None
                else self.deterioration_confirmed_at
            ),
        )

    def with_evaluation(
        self,
        *,
        disposition: str | AlertDisposition,
        deterioration_confirmed_at: datetime | None = None,
        actor: str | None = None,
        now: datetime | None = None,
        close: bool = False,
    ) -> Alert:
        """Return a copy of this alert updated with evaluation disposition and deterioration."""
        disp_val = AlertDisposition.from_str(disposition).value
        if (
            self.disposition == disp_val
            and self.deterioration_confirmed_at == deterioration_confirmed_at
        ):
            # Backfill is repeatable.  Do not rewrite audit timestamps or count
            # an unchanged evaluation as an update on every retry.
            return self
        changes: dict[str, Any] = {
            "disposition": disp_val,
            "deterioration_confirmed_at": deterioration_confirmed_at,
        }
        if actor is not None:
            changes["disposition_set_by"] = actor.strip()
        if now is not None:
            changes["disposition_set_at"] = now
        if close:
            changes["status"] = "closed"
            if now is not None and self.closed_at is None:
                changes["closed_at"] = now
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "alert_level": self.alert_level.value,
            "alert_reason_code": self.alert_reason_code,
            "evidence_json": self.evidence_json,
            "opened_at": self.opened_at.isoformat(),
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_version_id": self.policy_version_id,
            "closed_at": self.closed_at.isoformat() if self.closed_at else None,
            "status": self.status,
            "acknowledged_by": self.acknowledged_by,
            "acknowledged_at": self.acknowledged_at.isoformat() if self.acknowledged_at else None,
            "acknowledgement_note": self.acknowledgement_note,
            "disposition": (
                self.disposition.value
                if isinstance(self.disposition, AlertDisposition)
                else self.disposition
            ),
            "disposition_set_by": self.disposition_set_by,
            "disposition_set_at": (
                self.disposition_set_at.isoformat() if self.disposition_set_at else None
            ),
            "deterioration_confirmed_at": (
                self.deterioration_confirmed_at.isoformat()
                if self.deterioration_confirmed_at
                else None
            ),
            "lead_time_days": self.lead_time_days,
        }


@dataclass(frozen=True)
class InterventionHandoff:
    handoff_id: str
    tenant_id: str
    alert_id: str
    store_id: str
    intervention_type: str
    eligibility_status: str
    action_set_json: dict[str, Any]
    created_at: datetime
    status: str = "proposed"
    executed_by: str | None = None
    executed_at: datetime | None = None
    intervention_id: str | None = None

    def execute(
        self, *, actor: str, intervention_id: str | None = None, now: datetime
    ) -> InterventionHandoff:
        """Return a dispatched copy that links this handoff to an intervention.

        A handoff is *executable*: dispatching it records who acted, when, and
        the InterventionOps case it opened, and moves it out of ``proposed`` so
        it cannot be dispatched twice.
        """

        if not actor or not actor.strip():
            raise ForecastOpsError("handoff execution requires an actor")
        if self.status == "dispatched":
            raise ForecastOpsError(f"handoff {self.handoff_id} is already dispatched")
        return replace(
            self,
            status="dispatched",
            executed_by=actor,
            executed_at=now,
            intervention_id=intervention_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "tenant_id": self.tenant_id,
            "alert_id": self.alert_id,
            "store_id": self.store_id,
            "intervention_type": self.intervention_type,
            "eligibility_status": self.eligibility_status,
            "action_set_json": self.action_set_json,
            "created_at": self.created_at.isoformat(),
            "status": self.status,
            "executed_by": self.executed_by,
            "executed_at": self.executed_at.isoformat() if self.executed_at else None,
            "intervention_id": self.intervention_id,
        }


def build_store_timeseries(
    observations: Iterable[StoreDayObservation | Mapping[str, Any]],
    *,
    tenant_id: str,
) -> list[ForecastSeries]:
    normalized_tenant_id = str(tenant_id or "").strip()
    if not normalized_tenant_id:
        raise ForecastOpsError("tenant_id is required to build ForecastOps timeseries")
    grouped: dict[str, list[StoreDayObservation]] = defaultdict(list)
    for observation in observations:
        item = _coerce_observation(observation)
        grouped[item.store_id].append(item)
    return [
        ForecastSeries(
            tenant_id=normalized_tenant_id,
            store_id=store_id,
            observations=tuple(sorted(items, key=lambda item: item.business_date)),
        )
        for store_id, items in sorted(grouped.items())
    ]


def forecast_stores(
    inputs: Iterable[ForecastInput | Mapping[str, Any]],
    *,
    prediction_origin_time: datetime | None = None,
    scored_at: datetime | None = None,
    prediction_run_id: str | None = None,
    engine: ForecastEngine | None = None,
    policy_repository: DecisionPolicyRepository | None = None,
) -> tuple[list[ForecastOutput], list[Alert], list[InterventionHandoff]]:
    scored_time = scored_at or datetime.now(UTC)
    scored_time = _utc_datetime(scored_time)
    run_id = prediction_run_id or f"forecast-run-{uuid4()}"
    normalized_inputs = tuple(
        item if isinstance(item, ForecastInput) else ForecastInput.from_mapping(item)
        for item in inputs
    )
    if policy_repository is None:
        raise ForecastAlertPolicyError(
            "forecast alert policy_repository is required; refusing to produce alerts"
        )
    outputs: list[ForecastOutput] = []
    alerts: list[Alert] = []
    handoffs: list[InterventionHandoff] = []
    for item in normalized_inputs:
        forecast_input = _coerce_forecast_input(item)
        if not str(forecast_input.tenant_id or "").strip():
            raise ForecastOpsError("tenant_id is required for ForecastOps forecasting")
        output = _forecast_one(
            forecast_input,
            prediction_origin_time=prediction_origin_time or forecast_input.prediction_origin_time,
            scored_at=scored_time,
            prediction_run_id=run_id,
            engine=engine,
        )
        outputs.append(output)
        alert = _alert_for(
            output,
            opened_at=scored_time,
            policy_repository=policy_repository,
        )
        alerts.append(alert)
        handoff = _handoff_for(alert, output, created_at=scored_time)
        if handoff is not None:
            handoffs.append(handoff)
    return outputs, alerts, handoffs


def _forecast_one(
    forecast_input: ForecastInput,
    *,
    prediction_origin_time: datetime,
    scored_at: datetime,
    prediction_run_id: str,
    engine: ForecastEngine | None = None,
) -> ForecastOutput:
    if forecast_input.horizon_days % 7:
        raise ForecastOpsError("ForecastOps horizon_days must be a whole number of weeks")
    selected_horizon_weeks = forecast_input.horizon_days // 7
    if selected_horizon_weeks not in FORECAST_HORIZON_WEEKS:
        supported = ", ".join(str(weeks * 7) for weeks in FORECAST_HORIZON_WEEKS)
        raise ForecastOpsError(
            f"ForecastOps horizon_days must be one of the canonical values: {supported}"
        )
    spec = forecast_input.validate_sources()

    origin = _utc_datetime(prediction_origin_time)
    if spec.dimension is not OperationalDimension.REVENUE:
        coerced_events = coerce_operational_events(
            spec.dimension.value,
            forecast_input.operational_events,
            default_tenant_id=str(forecast_input.tenant_id),
            default_store_id=forecast_input.store_id,
        )
        agg = _aggregate_event_dimension(
            spec=spec,
            tenant_id=str(forecast_input.tenant_id),
            store_id=forecast_input.store_id,
            events=coerced_events,
            as_of=origin,
        )
        if spec.dimension is OperationalDimension.UNIT_COST:
            band_val = (
                round(float(agg.numerator), 4)
                if agg.unknown_reason is None and agg.numerator is not None
                else 0.0
            )
        else:
            band_val = (
                round(float(agg.metric_value), 4)
                if agg.unknown_reason is None and agg.metric_value is not None
                else 0.0
            )
        # Storage columns are NOT NULL, so the observed window value is
        # retained in the band columns, but it is explicitly an observation:
        # readers must not present it as a P10/P50/P90 forecast per horizon.
        constant_band = ForecastBand(p10=band_val, p50=band_val, p90=band_val)
        bands = {f"w{weeks}": constant_band for weeks in FORECAST_HORIZON_WEEKS}
        details: dict[str, Any] = {
            **agg.extra,
            "value_kind": OBSERVED_WINDOW_VALUE_KIND,
            "window": spec.window,
            "window_anchor_date": agg.window_anchor_date,
            "window_start": agg.window_start.isoformat() if agg.window_start else None,
            "window_end": agg.window_end.isoformat() if agg.window_end else None,
            "model_trained": False,
        }
        if agg.unknown_reason is not None:
            details["unknown_reason"] = agg.unknown_reason
        event_output_id = forecast_output_identity(
            prediction_run_id,
            str(forecast_input.tenant_id),
            forecast_input.store_id,
            selected_horizon_weeks,
            spec.dimension.value,
        )
        event_model_version = f"operational-event-producer-{spec.dimension.value}-v1"
        event_model_name = f"operational_dimension_{spec.dimension.value}"
        event_model_metadata = {
            "value_kind": OBSERVED_WINDOW_VALUE_KIND,
            "producer_kind": "operational_event_rule",
            "dimension": spec.dimension.value,
            "model_trained": False,
            "data_provenance": agg.provenance,
            "source_event_count": len(agg.source_event_ids),
        }
        event_index, event_calibrated = build_turning_point_outputs(
            ForecastOutputBinding.for_output(
                forecast_output_id=event_output_id,
                prediction_run_id=prediction_run_id,
                target_metric=spec.dimension.value,
                horizon_days=forecast_input.horizon_days,
                engine_name="operational_event_producer",
                model_name=event_model_name,
                model_version=event_model_version,
                feature_version=FORECASTOPS_FEATURE_VERSION,
                model_metadata=event_model_metadata,
                source_snapshot_ids=agg.source_snapshot_ids,
                prediction_origin_time=origin,
            ),
            index_unobserved_reason=TURNING_POINT_NOT_APPLICABLE,
            calibrated_unobserved_reason=TURNING_POINT_NOT_APPLICABLE,
        )
        return ForecastOutput(
            forecast_output_id=event_output_id,
            tenant_id=str(forecast_input.tenant_id),
            store_id=forecast_input.store_id,
            prediction_run_id=prediction_run_id,
            horizon_days=forecast_input.horizon_days,
            target_metric=spec.dimension.value,
            p10=band_val,
            p50=band_val,
            p90=band_val,
            w4=bands["w4"],
            w8=bands["w8"],
            w12=bands["w12"],
            w24=bands["w24"],
            trajectory_class="plateau",
            turning_point_index=event_index,
            turning_point_calibrated_probability=event_calibrated,
            sitescore_gap_ratio=float(agg.metric_value) if agg.metric_value is not None else 0.0,
            actual_revenue=float(agg.numerator) if agg.numerator is not None else 0.0,
            sitescore_baseline_p50=agg.denominator,
            model_version=event_model_version,
            feature_version=FORECASTOPS_FEATURE_VERSION,
            policy_version=FOUR_LIGHT_POLICY_VERSION,
            prediction_origin_time=origin,
            scored_at=scored_at,
            source_snapshot_ids=tuple(agg.source_snapshot_ids),
            engine_name="operational_event_producer",
            model_name=event_model_name,
            model_metadata=event_model_metadata,
            data_staleness_days=agg.staleness_days,
            data_quality_score=agg.data_quality_score,
            observation_count=agg.observation_count,
            source_event_ids=tuple(agg.source_event_ids),
            metric_numerator=agg.numerator,
            metric_denominator=agg.denominator,
            metric_value=agg.metric_value,
            data_provenance=agg.provenance,
            calculation_details=details,
        )

    observations = forecast_input.observations
    data_staleness_days: int | None = None
    data_quality_score: float | None = None
    if not observations:
        actual = 0.0
        baseline = None
        source_snapshot_ids: tuple[str, ...] = ()
        p50 = 0.0
        trajectory_class = "plateau"
    else:
        latest = observations[-1]
        actual = latest.actual_revenue
        baseline = latest.site_score_baseline_p50
        data_staleness_days = max(
            (origin.date() - latest.business_date).days,
            0,
        )
        if any(observation.data_quality_score is None for observation in observations):
            data_quality_score = None
        else:
            data_quality_score = min(
                float(observation.data_quality_score) for observation in observations
            )
        source_snapshot_ids = tuple(
            snapshot_id
            for observation in observations
            for snapshot_id in observation.source_snapshot_ids
        )
        recent = observations[-7:]
        trailing_avg = sum(observation.actual_revenue for observation in recent) / len(recent)
        p50 = round(max(trailing_avg, 0.0), 2)
        first = observations[0].actual_revenue
        delta_ratio = (actual - first) / max(first, 1.0)
        trajectory_class = _trajectory_class(delta_ratio)

    if engine is None:
        spread = _prediction_spread(observations)
        bands = _forecast_bands(p50=p50, spread=spread, trajectory_class=trajectory_class)
        model_version = FORECASTOPS_MODEL_VERSION
        engine_name = "baseline"
        model_name = "trailing_average"
        model_metadata = {
            "algorithm": "trailing_average_with_residual_interval",
            "interval": "residual_cv_central_80",
        }
    else:
        engine_result = engine.fit_predict(forecast_input)
        missing_horizons = set(FORECAST_HORIZON_WEEKS) - set(engine_result.bands)
        if missing_horizons:
            missing = ", ".join(str(value) for value in sorted(missing_horizons))
            raise ForecastEngineError(
                f"{engine_result.engine_name} did not return forecast horizons: {missing}"
            )
        bands = {
            f"w{weeks}": _ordered_band(engine_result.bands[weeks])
            for weeks in FORECAST_HORIZON_WEEKS
        }
        model_version = engine_result.model_version
        engine_name = engine_result.engine_name
        model_name = engine_result.model_name
        model_metadata = dict(engine_result.metadata)

    selected_band = bands[f"w{selected_horizon_weeks}"]
    gap_ratio = _sitescore_gap_ratio(actual=actual, baseline=baseline)
    metric_value = (
        gap_ratio if baseline is not None and baseline > 0 and observations else None
    )
    forecast_output_id = forecast_output_identity(
        prediction_run_id,
        str(forecast_input.tenant_id),
        forecast_input.store_id,
        selected_horizon_weeks,
        spec.dimension.value,
    )
    turning_point_index, turning_point_calibrated_probability = build_turning_point_outputs(
        ForecastOutputBinding.for_output(
            forecast_output_id=forecast_output_id,
            prediction_run_id=prediction_run_id,
            target_metric=spec.dimension.value,
            horizon_days=forecast_input.horizon_days,
            engine_name=engine_name,
            model_name=model_name,
            model_version=model_version,
            feature_version=FORECASTOPS_FEATURE_VERSION,
            model_metadata=model_metadata,
            source_snapshot_ids=source_snapshot_ids,
            prediction_origin_time=origin,
        ),
        observations=observations,
    )
    return ForecastOutput(
        forecast_output_id=forecast_output_id,
        tenant_id=str(forecast_input.tenant_id),
        store_id=forecast_input.store_id,
        prediction_run_id=prediction_run_id,
        horizon_days=forecast_input.horizon_days,
        target_metric=spec.dimension.value,
        p10=selected_band.p10,
        p50=selected_band.p50,
        p90=selected_band.p90,
        w4=bands["w4"],
        w8=bands["w8"],
        w12=bands["w12"],
        w24=bands["w24"],
        trajectory_class=trajectory_class,
        turning_point_index=turning_point_index,
        turning_point_calibrated_probability=turning_point_calibrated_probability,
        sitescore_gap_ratio=gap_ratio,
        actual_revenue=actual,
        sitescore_baseline_p50=baseline,
        model_version=model_version,
        feature_version=FORECASTOPS_FEATURE_VERSION,
        policy_version=FOUR_LIGHT_POLICY_VERSION,
        prediction_origin_time=origin,
        scored_at=scored_at,
        source_snapshot_ids=source_snapshot_ids,
        engine_name=engine_name,
        model_name=model_name,
        model_metadata=model_metadata,
        data_staleness_days=data_staleness_days,
        data_quality_score=data_quality_score,
        observation_count=len(observations),
        metric_numerator=actual if observations else None,
        metric_denominator=baseline,
        metric_value=metric_value,
    )


def _alert_for(
    output: ForecastOutput,
    *,
    opened_at: datetime,
    policy_repository: DecisionPolicyRepository | None = None,
) -> Alert:
    if policy_repository is None:
        raise ForecastAlertPolicyError(
            "forecast alert policy_repository is required; refusing to produce an alert"
        )
    policy = resolve_policy(
        policy_repository,
        policy_kind=FORECAST_ALERT_POLICY_KIND,
        tenant_id=output.tenant_id,
        at=_utc_datetime(opened_at),
    )
    spec = resolve_operational_dimension(output.target_metric)
    if spec is None or spec.dimension.value != str(output.target_metric or "").strip().lower():
        raise ForecastAlertPolicyError(
            f"unsupported operational dimension {output.target_metric!r}"
        )
    evaluation = evaluate_forecast_alert_policy(policy, output)
    evidence_json: dict[str, Any] = {
        "actual_revenue": output.actual_revenue,
        "forecast_p50": output.p50,
        "sitescore_baseline_p50": output.sitescore_baseline_p50,
        "sitescore_gap_ratio": output.sitescore_gap_ratio,
        "target_metric": spec.dimension.value,
        "operational_dimension": spec.dimension.value,
        "light_dimension": spec.light_dimension,
        "observation_status": evaluation.observation_status,
        "unknown_reason": evaluation.unknown_reason,
        "metric_definition": spec.to_dict(),
        "metric_value": (
            output.metric_value if output.metric_value is not None else output.sitescore_gap_ratio
        ),
        "numerator": (
            output.metric_numerator if output.metric_numerator is not None else output.actual_revenue
        ),
        "denominator": (
            output.metric_denominator
            if output.metric_denominator is not None
            else output.sitescore_baseline_p50
        ),
        "source_snapshot_ids": list(output.source_snapshot_ids),
        "trajectory_class": output.trajectory_class,
        "engine_name": output.engine_name,
        "model_name": output.model_name,
        "model_version": output.model_version,
        # Keep the existing public label while also preserving the
        # tenant-bound registry identity and semver that governed this
        # alert.
        "policy_id": policy.policy_id,
        "policy_version": policy.policy_label,
        "policy_version_id": policy.policy_version_id,
        "policy_semver": policy.policy_version,
        "declared_inputs": list(policy.declared_inputs),
        "policy_parameters": dict(policy.parameters),
        "data_quality_guard": evaluation.quality_guard,
        "threshold_alert_level": evaluation.threshold_alert_level.value,
    }
    if (
        output.engine_name == "operational_event_producer"
        or output.source_event_ids
        or output.data_provenance is not None
        or output.calculation_details
    ):
        evidence_json.update(
            {
                "source_event_ids": list(output.source_event_ids),
                "data_provenance": output.data_provenance or "SIMULATED",
                "model_trained": False,
                "as_of": _utc_datetime(output.prediction_origin_time).isoformat(),
                "staleness_days": output.data_staleness_days,
                **dict(output.calculation_details),
            }
        )
    return Alert(
        alert_id=_stable_id(
            "forecast-alert",
            output.forecast_output_id,
            policy.policy_version_id,
        ),
        tenant_id=output.tenant_id,
        store_id=output.store_id,
        alert_level=evaluation.alert_level,
        alert_reason_code=evaluation.alert_reason_code,
        evidence_json=evidence_json,
        opened_at=opened_at,
        policy_id=policy.policy_id,
        policy_version=policy.policy_label,
        policy_version_id=policy.policy_version_id,
    )


def _handoff_for(
    alert: Alert,
    output: ForecastOutput,
    *,
    created_at: datetime,
) -> InterventionHandoff | None:
    if alert.alert_level not in {AlertLevel.ORANGE, AlertLevel.RED}:
        return None
    spec = resolve_operational_dimension(output.target_metric)
    dim = spec.dimension if spec is not None else OperationalDimension.REVENUE
    if dim is OperationalDimension.EQUIPMENT_DOWNTIME or alert.alert_level is AlertLevel.RED:
        intervention_type = "maintenance"
    elif dim is not OperationalDimension.REVENUE:
        intervention_type = "operations"
    else:
        intervention_type = "promotion"
    return InterventionHandoff(
        handoff_id=_stable_id("intervention-handoff", alert.alert_id),
        tenant_id=output.tenant_id,
        alert_id=alert.alert_id,
        store_id=alert.store_id,
        intervention_type=intervention_type,
        eligibility_status="manual_review" if alert.alert_level is AlertLevel.RED else "eligible",
        action_set_json={
            "trigger_alert_level": alert.alert_level.value,
            "trigger_reason_code": alert.alert_reason_code,
            "recommended_actions": _recommended_actions(alert.alert_level, output),
            "evidence": alert.evidence_json,
        },
        created_at=created_at,
    )


def _recommended_actions(level: AlertLevel, output: ForecastOutput) -> list[str]:
    return _recommended_actions_for_dimension(
        level=level,
        dimension_key=output.target_metric,
        trajectory_class=output.trajectory_class,
    )


def _recommended_actions_for_dimension(
    *,
    level: AlertLevel,
    dimension_key: str,
    trajectory_class: str = "plateau",
) -> list[str]:
    spec = resolve_operational_dimension(dimension_key)
    dim = spec.dimension if spec is not None else OperationalDimension.REVENUE
    if dim is OperationalDimension.UNIT_COST:
        return (
            ["review_unit_cost_drivers", "open_recovery_plan"]
            if level is AlertLevel.RED
            else ["review_unit_cost_drivers", "create_intervention_candidate"]
        )
    if dim is OperationalDimension.CS_TOPIC:
        return (
            ["triage_cs_topic_cluster", "review_staffing", "open_recovery_plan"]
            if level is AlertLevel.RED
            else ["triage_cs_topic_cluster", "review_staffing"]
        )
    if dim is OperationalDimension.EQUIPMENT_DOWNTIME:
        return (
            ["dispatch_equipment_maintenance", "inspect_machine_uptime", "open_recovery_plan"]
            if level is AlertLevel.RED
            else ["dispatch_equipment_maintenance", "inspect_machine_uptime"]
        )
    if level is AlertLevel.RED:
        return ["inspect_machine_uptime", "review_staffing", "open_recovery_plan"]
    if trajectory_class == "declining":
        return ["launch_local_promotion", "review_price_packaging"]
    return ["review_local_demand", "create_intervention_candidate"]


def _require_event_source_snapshots(event_id: str, source_snapshot_ids: Any) -> None:
    """Every operational event names the source snapshot it was read from.

    The StoreOps evidence contract refuses an output without source snapshots,
    so an event lacking one must be refused here, before it can raise an alert
    whose detail and export could never be read back.
    """

    if (
        not isinstance(source_snapshot_ids, tuple)
        or not source_snapshot_ids
        or not all(isinstance(value, str) and value.strip() for value in source_snapshot_ids)
    ):
        raise ForecastOpsError(
            f"event {event_id!r} must cite at least one non-empty source_snapshot_id"
        )


def _event_source_snapshot_ids(data: Mapping[str, Any]) -> tuple[str, ...]:
    raw = data.get("source_snapshot_ids")
    if raw is None or isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise ForecastOpsError(
            f"event {data.get('event_id')!r} must cite source_snapshot_ids as a list"
        )
    return tuple(str(value) for value in raw)


@dataclass(frozen=True)
class UnitCostEvent:
    event_id: str
    tenant_id: str
    store_id: str
    business_date: date
    total_cost: float
    service_units: float | None
    baseline_unit_cost: float | None
    source_snapshot_ids: tuple[str, ...] = ()
    data_provenance: str = "SIMULATED"
    data_quality_score: float | None = None

    def __post_init__(self) -> None:
        _require_event_source_snapshots(self.event_id, self.source_snapshot_ids)

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        default_tenant_id: str | None = None,
        default_store_id: str | None = None,
    ) -> UnitCostEvent:
        tenant_id = str(data.get("tenant_id") or default_tenant_id or "").strip()
        store_id = str(data.get("store_id") or default_store_id or "").strip()
        if default_tenant_id and tenant_id != str(default_tenant_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to tenant {tenant_id!r}, expected {default_tenant_id!r}"
            )
        if default_store_id and store_id != str(default_store_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to store {store_id!r}, expected {default_store_id!r}"
            )
        return cls(
            event_id=str(data["event_id"]),
            tenant_id=tenant_id,
            store_id=store_id,
            business_date=_parse_date(data.get("business_date") or data.get("date")),
            total_cost=float(data["total_cost"]),
            service_units=_optional_float(data.get("service_units")),
            baseline_unit_cost=_optional_float(data.get("baseline_unit_cost")),
            source_snapshot_ids=_event_source_snapshot_ids(data),
            data_provenance=str(data.get("data_provenance") or "SIMULATED"),
            data_quality_score=_optional_bounded_float(data.get("data_quality_score")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "business_date": self.business_date.isoformat(),
            "total_cost": self.total_cost,
            "service_units": self.service_units,
            "baseline_unit_cost": self.baseline_unit_cost,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "data_provenance": self.data_provenance,
            "data_quality_score": self.data_quality_score,
        }


@dataclass(frozen=True)
class CustomerServiceTopicEvent:
    event_id: str
    tenant_id: str
    store_id: str
    business_date: date
    topic: str
    topic_case_count: int
    total_service_orders: int | None
    source_snapshot_ids: tuple[str, ...] = ()
    data_provenance: str = "SIMULATED"
    data_quality_score: float | None = None

    def __post_init__(self) -> None:
        _require_event_source_snapshots(self.event_id, self.source_snapshot_ids)

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        default_tenant_id: str | None = None,
        default_store_id: str | None = None,
    ) -> CustomerServiceTopicEvent:
        tenant_id = str(data.get("tenant_id") or default_tenant_id or "").strip()
        store_id = str(data.get("store_id") or default_store_id or "").strip()
        if default_tenant_id and tenant_id != str(default_tenant_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to tenant {tenant_id!r}, expected {default_tenant_id!r}"
            )
        if default_store_id and store_id != str(default_store_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to store {store_id!r}, expected {default_store_id!r}"
            )
        return cls(
            event_id=str(data["event_id"]),
            tenant_id=tenant_id,
            store_id=store_id,
            business_date=_parse_date(data.get("business_date") or data.get("date")),
            topic=str(data["topic"]),
            topic_case_count=int(data["topic_case_count"]),
            total_service_orders=(
                int(data["total_service_orders"])
                if data.get("total_service_orders") is not None else None
            ),
            source_snapshot_ids=_event_source_snapshot_ids(data),
            data_provenance=str(data.get("data_provenance") or "SIMULATED"),
            data_quality_score=_optional_bounded_float(data.get("data_quality_score")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "business_date": self.business_date.isoformat(),
            "topic": self.topic,
            "topic_case_count": self.topic_case_count,
            "total_service_orders": self.total_service_orders,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "data_provenance": self.data_provenance,
            "data_quality_score": self.data_quality_score,
        }


@dataclass(frozen=True)
class EquipmentDowntimeEvent:
    event_id: str
    tenant_id: str
    store_id: str
    business_date: date
    machine_id: str
    downtime_minutes: float
    scheduled_minutes: float | None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    fault_code: str | None = None
    source_snapshot_ids: tuple[str, ...] = ()
    data_provenance: str = "SIMULATED"
    data_quality_score: float | None = None

    def __post_init__(self) -> None:
        """A timed outage needs both bounds and cannot exceed its own span."""

        _require_event_source_snapshots(self.event_id, self.source_snapshot_ids)
        if (self.started_at is None) != (self.ended_at is None):
            raise ForecastOpsError(
                f"event {self.event_id!r} must provide both started_at and ended_at, or neither"
            )
        if not math.isfinite(float(self.downtime_minutes)) or self.downtime_minutes < 0:
            raise ForecastOpsError(
                f"event {self.event_id!r} has an invalid downtime_minutes"
            )
        if self.started_at is not None and self.ended_at is not None:
            span_minutes = (
                _utc_datetime(self.ended_at) - _utc_datetime(self.started_at)
            ).total_seconds() / 60.0
            if span_minutes < 0:
                raise ForecastOpsError(
                    f"event {self.event_id!r} ends before it starts"
                )
            if self.downtime_minutes > span_minutes + 1e-6:
                raise ForecastOpsError(
                    f"event {self.event_id!r} downtime_minutes exceeds its started_at/ended_at span"
                )

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        default_tenant_id: str | None = None,
        default_store_id: str | None = None,
    ) -> EquipmentDowntimeEvent:
        tenant_id = str(data.get("tenant_id") or default_tenant_id or "").strip()
        store_id = str(data.get("store_id") or default_store_id or "").strip()
        if default_tenant_id and tenant_id != str(default_tenant_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to tenant {tenant_id!r}, expected {default_tenant_id!r}"
            )
        if default_store_id and store_id != str(default_store_id).strip():
            raise ForecastOpsError(
                f"event {data.get('event_id')!r} belongs to store {store_id!r}, expected {default_store_id!r}"
            )
        raw_started = data.get("started_at")
        raw_ended = data.get("ended_at")
        return cls(
            event_id=str(data["event_id"]),
            tenant_id=tenant_id,
            store_id=store_id,
            business_date=_parse_date(data.get("business_date") or data.get("date")),
            machine_id=str(data["machine_id"]),
            downtime_minutes=float(data["downtime_minutes"]),
            scheduled_minutes=_optional_float(data.get("scheduled_minutes")),
            started_at=_parse_datetime(raw_started) if raw_started not in {None, ""} else None,
            ended_at=_parse_datetime(raw_ended) if raw_ended not in {None, ""} else None,
            fault_code=str(data["fault_code"]) if data.get("fault_code") not in {None, ""} else None,
            source_snapshot_ids=_event_source_snapshot_ids(data),
            data_provenance=str(data.get("data_provenance") or "SIMULATED"),
            data_quality_score=_optional_bounded_float(data.get("data_quality_score")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "business_date": self.business_date.isoformat(),
            "machine_id": self.machine_id,
            "downtime_minutes": self.downtime_minutes,
            "scheduled_minutes": self.scheduled_minutes,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "fault_code": self.fault_code,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "data_provenance": self.data_provenance,
            "data_quality_score": self.data_quality_score,
        }


_EVENT_TYPE_BY_DIMENSION: dict[OperationalDimension, type[UnitCostEvent | CustomerServiceTopicEvent | EquipmentDowntimeEvent]] = {
    OperationalDimension.UNIT_COST: UnitCostEvent,
    OperationalDimension.CS_TOPIC: CustomerServiceTopicEvent,
    OperationalDimension.EQUIPMENT_DOWNTIME: EquipmentDowntimeEvent,
}


def coerce_operational_events(
    target_metric: str,
    events: Iterable[Any],
    *,
    default_tenant_id: str | None = None,
    default_store_id: str | None = None,
) -> tuple[UnitCostEvent | CustomerServiceTopicEvent | EquipmentDowntimeEvent, ...]:
    """Coerce and validate operational dimension events against tenant/store scope."""
    spec = resolve_operational_dimension(target_metric)
    if spec is None or spec.dimension not in _EVENT_TYPE_BY_DIMENSION:
        raise ForecastOpsError(
            f"operational events are not supported for dimension {target_metric!r}"
        )
    if isinstance(events, (str, bytes)) or not isinstance(events, Iterable):
        raise ForecastOpsError(
            f"operational events for {spec.dimension.value!r} must be a sequence"
        )
    expected_cls = _EVENT_TYPE_BY_DIMENSION[spec.dimension]
    norm_tenant = str(default_tenant_id).strip() if default_tenant_id else None
    norm_store = str(default_store_id).strip() if default_store_id else None
    coerced: list[UnitCostEvent | CustomerServiceTopicEvent | EquipmentDowntimeEvent] = []
    for raw in events:
        if isinstance(raw, expected_cls):
            event = raw
        elif isinstance(raw, Mapping):
            try:
                event = expected_cls.from_mapping(
                    raw,
                    default_tenant_id=norm_tenant,
                    default_store_id=norm_store,
                )
            except ForecastOpsError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise ForecastOpsError(
                    f"invalid event fields for dimension {spec.dimension.value!r}"
                ) from exc
        else:
            raise ForecastOpsError(
                f"invalid event type {type(raw).__name__} for dimension {spec.dimension.value!r}"
            )
        if norm_tenant and str(event.tenant_id or "").strip() != norm_tenant:
            raise ForecastOpsError(
                f"event {event.event_id!r} belongs to tenant {event.tenant_id!r}, expected {norm_tenant!r}"
            )
        if norm_store and str(event.store_id or "").strip() != norm_store:
            raise ForecastOpsError(
                f"event {event.event_id!r} belongs to store {event.store_id!r}, expected {norm_store!r}"
            )
        coerced.append(event)
    return tuple(coerced)


@dataclass(frozen=True)
class _OperationalEventAggregation:
    observation_count: int
    numerator: float | None
    denominator: float | None
    metric_value: float | None
    unknown_reason: str | None
    source_event_ids: tuple[str, ...]
    source_snapshot_ids: tuple[str, ...]
    provenance: str
    data_quality_score: float | None
    staleness_days: int | None
    window_anchor_date: str | None
    extra: dict[str, Any]
    window_start: datetime | None = None
    window_end: datetime | None = None


_MINUTES_PER_DAY = 24 * 60


def _business_day_interval(business_date: date) -> tuple[datetime, datetime]:
    start = datetime.combine(business_date, time.min, tzinfo=UTC)
    return start, start + timedelta(days=1)


def _event_interval(event: Any) -> tuple[datetime, datetime]:
    """The observed span of one event: its own bounds, else its business day."""

    started = getattr(event, "started_at", None)
    ended = getattr(event, "ended_at", None)
    if started is not None and ended is not None:
        return _utc_datetime(started), _utc_datetime(ended)
    return _business_day_interval(event.business_date)


def _overlap_minutes(
    interval: tuple[datetime, datetime],
    window_start: datetime,
    window_end: datetime,
) -> float:
    start = max(interval[0], window_start)
    end = min(interval[1], window_end)
    return max((end - start).total_seconds() / 60.0, 0.0)


def _in_window(
    interval: tuple[datetime, datetime],
    window_start: datetime,
    window_end: datetime,
) -> bool:
    if interval[0] == interval[1]:
        return window_start <= interval[0] <= window_end
    return interval[0] < window_end and interval[1] > window_start


def _windowed_downtime(
    window_events: Sequence[Any],
    *,
    window_start: datetime,
    window_end: datetime,
) -> tuple[float, float | None]:
    """Prorate outage and scheduled minutes onto ``[window_start, window_end)``.

    Outage minutes are attributed by each event's overlap with the window.
    Scheduled minutes are a machine-day schedule: one value per machine and
    business date (repeated events do not add it twice), prorated by the
    overlap of that business day with the window.
    """

    downtime = 0.0
    schedules: dict[tuple[str, date], float] = {}
    schedule_missing = False
    for event in window_events:
        interval = _event_interval(event)
        span = (interval[1] - interval[0]).total_seconds() / 60.0
        if span > 0:
            downtime += float(event.downtime_minutes) * (
                _overlap_minutes(interval, window_start, window_end) / span
            )
        else:
            downtime += float(event.downtime_minutes)
        if event.scheduled_minutes is None:
            schedule_missing = True
            continue
        key = (str(event.machine_id), event.business_date)
        schedules[key] = max(schedules.get(key, 0.0), float(event.scheduled_minutes))
    if schedule_missing:
        return downtime, None
    scheduled = sum(
        minutes
        * _overlap_minutes(_business_day_interval(business_date), window_start, window_end)
        / _MINUTES_PER_DAY
        for (_machine, business_date), minutes in schedules.items()
    )
    return downtime, scheduled


def _compute_dimension_events(
    dimension: OperationalDimension,
    window_events: Sequence[Any],
    *,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    if dimension is OperationalDimension.UNIT_COST:
        total_cost = sum(float(event.total_cost) for event in window_events)
        if any(event.service_units is None for event in window_events):
            return {
                "numerator": total_cost,
                "denominator": None,
                "metric_value": None,
                "unknown_reason": "missing_denominator",
            }
        total_units = sum(float(event.service_units) for event in window_events)
        baselines = [
            event.baseline_unit_cost
            for event in window_events
            if event.baseline_unit_cost is not None
        ]
        if total_units <= 0:
            return {
                "numerator": total_cost,
                "denominator": total_units,
                "metric_value": None,
                "unknown_reason": "zero_denominator",
            }
        if not baselines:
            return {
                "numerator": total_cost,
                "denominator": None,
                "metric_value": None,
                "unknown_reason": "missing_baseline",
            }
        baseline_unit_cost = float(baselines[-1])
        if baseline_unit_cost <= 0:
            return {
                "numerator": round(total_cost / total_units, 4),
                "denominator": baseline_unit_cost,
                "metric_value": None,
                "unknown_reason": "zero_denominator",
            }
        actual_unit_cost = total_cost / total_units
        deviation_ratio = round((actual_unit_cost - baseline_unit_cost) / baseline_unit_cost, 4)
        return {
            "numerator": round(actual_unit_cost, 4),
            "denominator": round(baseline_unit_cost, 4),
            "metric_value": deviation_ratio,
            "extra": {
                "total_cost": round(total_cost, 2),
                "service_units": round(total_units, 2),
            },
        }
    if dimension is OperationalDimension.CS_TOPIC:
        total_cases = sum(int(event.topic_case_count) for event in window_events)
        if any(event.total_service_orders is None for event in window_events):
            return {
                "numerator": float(total_cases),
                "denominator": None,
                "metric_value": None,
                "unknown_reason": "missing_denominator",
            }
        daily_orders: dict[date, int] = {}
        topic_counts: dict[str, int] = defaultdict(int)
        for event in window_events:
            topic_counts[str(event.topic)] += int(event.topic_case_count)
            previous = daily_orders.get(event.business_date)
            if previous is None or int(event.total_service_orders) > previous:
                daily_orders[event.business_date] = int(event.total_service_orders)
        total_orders = sum(daily_orders.values())
        if total_orders <= 0:
            return {
                "numerator": float(total_cases),
                "denominator": float(total_orders),
                "metric_value": None,
                "unknown_reason": "zero_denominator",
                "extra": {"topic_counts": dict(sorted(topic_counts.items()))},
            }
        ratio = round(total_cases / total_orders, 4)
        return {
            "numerator": float(total_cases),
            "denominator": float(total_orders),
            "metric_value": ratio,
            "extra": {"topic_counts": dict(sorted(topic_counts.items()))},
        }
    if dimension is OperationalDimension.EQUIPMENT_DOWNTIME:
        total_downtime, windowed_scheduled = _windowed_downtime(
            window_events, window_start=window_start, window_end=window_end,
        )
        if windowed_scheduled is None:
            return {
                "numerator": round(total_downtime, 2),
                "denominator": None,
                "metric_value": None,
                "unknown_reason": "missing_denominator",
            }
        total_scheduled = windowed_scheduled
        machine_ids = sorted({str(event.machine_id) for event in window_events})
        fault_codes = sorted({str(event.fault_code) for event in window_events if event.fault_code})
        if total_scheduled <= 0:
            return {
                "numerator": round(total_downtime, 2),
                "denominator": round(total_scheduled, 2),
                "metric_value": None,
                "unknown_reason": "zero_denominator",
                "extra": {"machine_ids": machine_ids, "fault_codes": fault_codes},
            }
        ratio = round(total_downtime / total_scheduled, 4)
        return {
            "numerator": round(total_downtime, 2),
            "denominator": round(total_scheduled, 2),
            "metric_value": ratio,
            "extra": {"machine_ids": machine_ids, "fault_codes": fault_codes},
        }
    raise ForecastOpsError(f"unsupported event dimension {dimension.value!r}")


def _aggregate_event_dimension(
    *,
    spec: OperationalDimensionSpec,
    tenant_id: str,
    store_id: str,
    events: Sequence[Any],
    as_of: datetime,
) -> _OperationalEventAggregation:
    normalized_tenant = str(tenant_id or "").strip()
    normalized_store = str(store_id or "").strip()
    if not normalized_tenant or not normalized_store:
        raise ForecastOpsError(
            "tenant_id and store_id are required for operational dimension evaluation"
        )
    for event in events:
        if str(event.tenant_id or "").strip() != normalized_tenant:
            raise ForecastOpsError(
                f"event {event.event_id!r} belongs to tenant {event.tenant_id!r}, expected {normalized_tenant!r}"
            )
        if str(event.store_id or "").strip() != normalized_store:
            raise ForecastOpsError(
                f"event {event.event_id!r} belongs to store {event.store_id!r}, expected {normalized_store!r}"
            )
    origin = _utc_datetime(as_of)
    # An event is evidence at ``origin`` only once its whole observed span has
    # elapsed: a timed outage by its ``ended_at``, a date-only daily bucket by
    # the end of its business day. A same-day future outage or a still-open
    # daily bucket cannot move the window past the evaluation time.
    eligible = [event for event in events if _event_interval(event)[1] <= origin]
    unobserved_event_ids = sorted(
        str(event.event_id) for event in events if _event_interval(event)[1] > origin
    )
    if not eligible:
        return _OperationalEventAggregation(
            observation_count=0,
            numerator=None,
            denominator=None,
            metric_value=None,
            unknown_reason="missing_data",
            source_event_ids=(),
            source_snapshot_ids=(),
            provenance="SIMULATED",
            data_quality_score=None,
            staleness_days=None,
            window_anchor_date=None,
            extra=(
                {"unobserved_event_ids": unobserved_event_ids}
                if unobserved_event_ids else {}
            ),
        )
    latest_date = max(event.business_date for event in eligible)
    # The window is a real time span ending at the latest fully observed event
    # end (never after ``origin``): rolling_7d covers seven days, rolling_24h
    # the 24 hours before the last outage ended (crossing midnight when the
    # events do). Lateness stays in business days, as on the revenue path:
    # the evaluation date minus the latest included business date.
    window_end = max(_event_interval(event)[1] for event in eligible)
    window_start = window_end - timedelta(days=spec.window_days)
    staleness_days = max((origin.date() - latest_date).days, 0)
    window_events = sorted(
        (
            event
            for event in eligible
            if _in_window(_event_interval(event), window_start, window_end)
        ),
        key=lambda item: (item.business_date, item.event_id),
    )
    source_event_ids = tuple(event.event_id for event in window_events)
    source_snapshot_ids = tuple(
        sorted({snap for event in window_events for snap in event.source_snapshot_ids})
    )
    provenance_values = {str(event.data_provenance or "SIMULATED") for event in window_events}
    provenance = (
        sorted(provenance_values)[0]
        if len(provenance_values) == 1
        else ("MIXED" if len(provenance_values) > 1 else "SIMULATED")
    )
    if any(event.data_quality_score is None for event in window_events):
        data_quality_score = None
    else:
        data_quality_score = min(float(event.data_quality_score) for event in window_events)
    computed = _compute_dimension_events(
        spec.dimension,
        window_events,
        window_start=window_start,
        window_end=window_end,
    )
    return _OperationalEventAggregation(
        observation_count=len(window_events),
        numerator=computed["numerator"],
        denominator=computed["denominator"],
        metric_value=computed["metric_value"],
        unknown_reason=computed.get("unknown_reason"),
        source_event_ids=source_event_ids,
        source_snapshot_ids=source_snapshot_ids,
        provenance=provenance,
        data_quality_score=data_quality_score,
        staleness_days=staleness_days,
        window_anchor_date=latest_date.isoformat(),
        extra={
            **dict(computed.get("extra") or {}),
            # The raw included events, retained with the output so the detail
            # view and export can verify every summed figure at its source.
            "source_events": [event.to_dict() for event in window_events],
            **(
                {"unobserved_event_ids": unobserved_event_ids}
                if unobserved_event_ids else {}
            ),
        },
        window_start=window_start,
        window_end=window_end,
    )


def evaluate_unit_cost_events(
    *,
    tenant_id: str,
    store_id: str,
    events: Sequence[UnitCostEvent],
    as_of: datetime,
    policy_repository: DecisionPolicyRepository | None,
    run_id: str | None = None,
) -> tuple[Alert, InterventionHandoff | None]:
    evaluated_at = _utc_datetime(as_of)
    _outputs, alerts, handoffs = forecast_stores(
        [
            ForecastInput(
                tenant_id=tenant_id,
                store_id=store_id,
                target_metric=OperationalDimension.UNIT_COST.value,
                prediction_origin_time=evaluated_at,
                operational_events=tuple(events),
            )
        ],
        prediction_origin_time=evaluated_at,
        scored_at=evaluated_at,
        prediction_run_id=run_id or f"event-eval-unit_cost-{evaluated_at.isoformat()}",
        policy_repository=policy_repository,
    )
    return alerts[0], (handoffs[0] if handoffs else None)


def evaluate_cs_topic_events(
    *,
    tenant_id: str,
    store_id: str,
    events: Sequence[CustomerServiceTopicEvent],
    as_of: datetime,
    policy_repository: DecisionPolicyRepository | None,
    run_id: str | None = None,
) -> tuple[Alert, InterventionHandoff | None]:
    evaluated_at = _utc_datetime(as_of)
    _outputs, alerts, handoffs = forecast_stores(
        [
            ForecastInput(
                tenant_id=tenant_id,
                store_id=store_id,
                target_metric=OperationalDimension.CS_TOPIC.value,
                prediction_origin_time=evaluated_at,
                operational_events=tuple(events),
            )
        ],
        prediction_origin_time=evaluated_at,
        scored_at=evaluated_at,
        prediction_run_id=run_id or f"event-eval-cs_topic-{evaluated_at.isoformat()}",
        policy_repository=policy_repository,
    )
    return alerts[0], (handoffs[0] if handoffs else None)


def evaluate_equipment_downtime_events(
    *,
    tenant_id: str,
    store_id: str,
    events: Sequence[EquipmentDowntimeEvent],
    as_of: datetime,
    policy_repository: DecisionPolicyRepository | None,
    run_id: str | None = None,
) -> tuple[Alert, InterventionHandoff | None]:
    evaluated_at = _utc_datetime(as_of)
    _outputs, alerts, handoffs = forecast_stores(
        [
            ForecastInput(
                tenant_id=tenant_id,
                store_id=store_id,
                target_metric=OperationalDimension.EQUIPMENT_DOWNTIME.value,
                prediction_origin_time=evaluated_at,
                operational_events=tuple(events),
            )
        ],
        prediction_origin_time=evaluated_at,
        scored_at=evaluated_at,
        prediction_run_id=run_id or f"event-eval-equipment_downtime-{evaluated_at.isoformat()}",
        policy_repository=policy_repository,
    )
    return alerts[0], (handoffs[0] if handoffs else None)


def _stable_id(prefix: str, *parts: str) -> str:
    value = ":".join((prefix, *(str(part) for part in parts)))
    return f"{prefix}-{uuid5(NAMESPACE_URL, value)}"


def _trajectory_class(delta_ratio: float) -> str:
    if delta_ratio >= 0.20:
        return "growing"
    if delta_ratio >= 0.05:
        return "ramping"
    if delta_ratio <= -0.10:
        return "declining"
    return "plateau"


def _prediction_spread(observations: tuple[StoreDayObservation, ...]) -> float:
    """Relative half-width of the P10/P90 revenue prediction band.

    Rather than a fixed fraction, the band width reflects how noisy the store's
    own revenue series is. A linear trend is fitted with ``numpy.polyfit`` and
    the standard deviation of the residuals around it (the variation the trend
    does not explain) drives the interval: ``spread = z_{0.90} * residual_cv``,
    a proper 80% central prediction interval, clamped to a sane range. Short
    series fall back to a wide default because their volatility estimate is
    unreliable.
    """
    revenues = [observation.actual_revenue for observation in observations]
    if len(revenues) < _MIN_VOLATILITY_POINTS:
        return _SMALL_SAMPLE_SPREAD
    values = np.asarray(revenues, dtype=float)
    level = float(values.mean())
    if level <= 0:
        return _SMALL_SAMPLE_SPREAD
    index = np.arange(values.size, dtype=float)
    slope, intercept = np.polyfit(index, values, 1)
    residuals = values - (slope * index + intercept)
    residual_std = float(np.sqrt(np.mean(residuals**2)))
    spread = _P10_P90_Z * (residual_std / level)
    return float(min(max(spread, _MIN_PREDICTION_SPREAD), _MAX_PREDICTION_SPREAD))


def _forecast_bands(
    *,
    p50: float,
    spread: float,
    trajectory_class: str,
) -> dict[str, ForecastBand]:
    trajectory_growth = {
        "growing": 0.08,
        "ramping": 0.04,
        "plateau": 0.0,
        "declining": -0.06,
    }[trajectory_class]
    bands: dict[str, ForecastBand] = {}
    for weeks in FORECAST_HORIZON_WEEKS:
        multiplier = max(0.0, 1.0 + trajectory_growth * ((weeks - 4) / 4))
        horizon_p50 = round(p50 * multiplier, 2)
        horizon_spread = spread + (weeks / 24) * 0.08
        bands[f"w{weeks}"] = ForecastBand(
            p10=round(horizon_p50 * (1.0 - horizon_spread), 2),
            p50=horizon_p50,
            p90=round(horizon_p50 * (1.0 + horizon_spread), 2),
        )
    return bands


def _sitescore_gap_ratio(*, actual: float, baseline: float | None) -> float:
    if baseline is None or baseline <= 0:
        return 0.0
    return round((actual - baseline) / baseline, 4)


def _ordered_band(band: ForecastBand) -> ForecastBand:
    p10, p50, p90 = sorted((max(0.0, band.p10), max(0.0, band.p50), max(0.0, band.p90)))
    return ForecastBand(p10=round(p10, 2), p50=round(p50, 2), p90=round(p90, 2))


def _coerce_forecast_input(item: ForecastInput | Mapping[str, Any]) -> ForecastInput:
    if isinstance(item, ForecastInput):
        return item
    return ForecastInput.from_mapping(item)


def _coerce_observation(item: StoreDayObservation | Mapping[str, Any]) -> StoreDayObservation:
    if isinstance(item, StoreDayObservation):
        return item
    return StoreDayObservation.from_mapping(item)


def _parse_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _utc_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_date(value: date | datetime | str | None) -> date:
    if value is None:
        return datetime.now(UTC).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _first_present(data: Mapping[str, Any], *keys: str, default: Any) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _bounded(value: Any, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, float(value)))


def _optional_bounded_float(
    value: Any, lower: float = 0.0, upper: float = 1.0
) -> float | None:
    if value is None:
        return None
    return _bounded(value, lower=lower, upper=upper)
