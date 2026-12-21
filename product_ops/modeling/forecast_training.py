"""Forecast-specific expansion from daily model-ready rows to horizon targets."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from statistics import fmean
from typing import Any
from uuid import UUID

from modules.forecastops.model_contract import FORECASTOPS_HORIZON_WEEKS

HISTORICAL_CORRECTION_EXCLUSION_REASON = (
    "HISTORICAL_CORRECTION_LABEL_MATURITY_PRECEDES_PREDICTION_ORIGIN"
)
HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON = (
    "HISTORICAL_CORRECTION_LABEL_MATURITY_OUTSIDE_HORIZON"
)


class ForecastHorizonContractError(ValueError):
    """Raised when daily rows cannot produce leakage-safe horizon targets."""


class HistoricalCorrectionPolicy(StrEnum):
    """Explicit policy for mid-series historical order corrections."""

    EXCLUDE_AFFECTED_ORIGINS = "exclude_affected_origins"
    FAIL_BATCH = "fail_batch"


@dataclass(frozen=True)
class ExcludedForecastHorizonSample:
    """Audit record for a horizon sample excluded by the correction policy."""

    entity_id: str
    tenant_id: str
    store_id: str
    origin_date: date
    horizon_weeks: int
    feature_snapshot_time: datetime
    prediction_origin_time: datetime
    label_maturity_time: datetime
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "origin_date": self.origin_date.isoformat(),
            "horizon_weeks": self.horizon_weeks,
            "feature_snapshot_time": self.feature_snapshot_time.isoformat(),
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
            "label_maturity_time": self.label_maturity_time.isoformat(),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ForecastHorizonExpansionResult:
    """Admitted horizon rows plus audit records of any excluded samples."""

    rows: tuple[dict[str, Any], ...]
    excluded_samples: tuple[ExcludedForecastHorizonSample, ...]
    policy: HistoricalCorrectionPolicy

    def training_rejection_reason(self) -> str | None:
        """Why these samples cannot train, or ``None`` when admitted rows exist."""
        if self.rows:
            return None
        if any(
            sample.reason == HISTORICAL_CORRECTION_EXCLUSION_REASON
            for sample in self.excluded_samples
        ):
            return "horizon label maturity cannot precede prediction origin"
        if self.excluded_samples:
            return "horizon label maturity cannot exceed declared horizon observation window"
        return "daily forecast rows do not contain a complete canonical horizon window"

    def summary(self) -> dict[str, Any]:
        return {
            "policy": self.policy.value,
            "training_rejection_reason": self.training_rejection_reason(),
            "admitted_count": len(self.rows),
            "excluded_count": len(self.excluded_samples),
            "exclusion_reason_counts": dict(
                sorted(Counter(s.reason for s in self.excluded_samples).items())
            ),
            "affected_stores": sorted({s.store_id for s in self.excluded_samples}),
            "affected_origin_dates": sorted(
                {s.origin_date.isoformat() for s in self.excluded_samples}
            ),
            "excluded_samples": [s.to_dict() for s in self.excluded_samples],
        }


def expand_forecast_horizon_samples(
    rows: Sequence[Mapping[str, Any]],
    *,
    historical_correction_policy: HistoricalCorrectionPolicy = (
        HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
    ),
) -> ForecastHorizonExpansionResult:
    """Expand daily model-ready rows into leakage-safe horizon targets.

    Under ``EXCLUDE_AFFECTED_ORIGINS``, two classes of samples affected by a
    later mid-series historical order correction are excluded with explicit
    audit records rather than aborting unrelated healthy origins:

    - samples whose label window already completed on or after its calendar
      horizon end yet precedes an updated ``prediction_origin_time`` (because a
      prior-window row was corrected later); and
    - samples whose ``label_maturity_time`` exceeds the declared horizon
      observation window ``prediction_origin_time + timedelta(weeks=horizon_weeks)``
      (because a row inside the future label window was corrected later).

    Genuinely premature labels (before the calendar horizon end) and feature
    timestamps violating ``feature_snapshot_time < prediction_origin_time``
    always fail closed. The DatasetSnapshot PIT maturity gate is unchanged.
    """
    try:
        policy = (
            historical_correction_policy
            if isinstance(historical_correction_policy, HistoricalCorrectionPolicy)
            else HistoricalCorrectionPolicy(historical_correction_policy)
        )
    except ValueError as exc:
        raise ForecastHorizonContractError(
            f"unsupported historical_correction_policy: {historical_correction_policy!r}"
        ) from exc

    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if "is_training_eligible" in row and row["is_training_eligible"] is not True:
            raise ForecastHorizonContractError(
                "forecast horizon rows must be training eligible"
            )
        tenant_id = str(row.get("tenant_id") or "").strip()
        store_id = str(row.get("store_id") or "").strip()
        if not tenant_id or not store_id:
            raise ForecastHorizonContractError(
                "forecast horizon training requires tenant_id and store_id"
            )
        grouped[(tenant_id, store_id)].append(row)

    expanded: list[dict[str, Any]] = []
    excluded_samples: list[ExcludedForecastHorizonSample] = []
    for (tenant_id, store_id), store_rows in sorted(grouped.items()):
        ordered = sorted(store_rows, key=lambda row: _date(row.get("date")))
        dates = [_date(row.get("date")) for row in ordered]
        if len(set(dates)) != len(dates):
            raise ForecastHorizonContractError(
                "forecast daily rows contain duplicate dates for tenant/store"
            )
        row_maturities = [_datetime(row.get("label_maturity_time")) for row in ordered]
        row_origins = [_datetime(row.get("prediction_origin_time")) for row in ordered]
        min_horizon = min(FORECASTOPS_HORIZON_WEEKS)
        store_has_normal_maturity_day = any(
            mat <= orig + timedelta(weeks=min_horizon)
            for mat, orig in zip(row_maturities, row_origins, strict=True)
        )
        for origin_index, origin in enumerate(ordered):
            origin_date = dates[origin_index]
            for horizon_weeks in FORECASTOPS_HORIZON_WEEKS:
                horizon_days = horizon_weeks * 7
                window = ordered[origin_index : origin_index + horizon_days]
                if len(window) != horizon_days:
                    continue
                expected_dates = [
                    origin_date + timedelta(days=offset) for offset in range(horizon_days)
                ]
                if [_date(row.get("date")) for row in window] != expected_dates:
                    continue
                revenues = [_finite_revenue(row.get("daily_net_revenue")) for row in window]
                label_maturity_time = max(
                    _datetime(row.get("label_maturity_time")) for row in window
                )
                feature_snapshot_time = _datetime(origin.get("feature_snapshot_time"))
                prediction_origin_time = _datetime(origin.get("prediction_origin_time"))
                if feature_snapshot_time >= prediction_origin_time:
                    raise ForecastHorizonContractError(
                        "feature_snapshot_time must precede prediction_origin_time"
                    )
                entity_id = (
                    f"{tenant_id}:{store_id}:{origin_date.isoformat()}:w{horizon_weeks}"
                )
                horizon_calendar_end = datetime.combine(
                    origin_date + timedelta(days=horizon_days),
                    time.min,
                    tzinfo=UTC,
                )
                horizon_window_end = prediction_origin_time + timedelta(weeks=horizon_weeks)
                origin_label_maturity = row_maturities[origin_index]
                causal_window_start = origin_date - timedelta(days=28)
                loaded_prior_maturities = [
                    mat
                    for d, mat in zip(dates, row_maturities, strict=True)
                    if causal_window_start <= d < origin_date
                ]
                raw_prior_maturity = origin.get("prior_feature_maturity_time")
                if raw_prior_maturity is not None:
                    prior_maturity = _datetime(raw_prior_maturity)
                    origin_day_start = datetime.combine(origin_date, time.min, tzinfo=UTC)
                    if prior_maturity < origin_day_start:
                        raise ForecastHorizonContractError(
                            "prior_feature_maturity_time cannot precede origin date"
                        )
                    if loaded_prior_maturities and prior_maturity < max(loaded_prior_maturities):
                        raise ForecastHorizonContractError(
                            "prior_feature_maturity_time cannot precede loaded prior-window label maturity"
                        )
                    if len(loaded_prior_maturities) == 28 and prior_maturity != max(
                        loaded_prior_maturities
                    ):
                        raise ForecastHorizonContractError(
                            "prior_feature_maturity_time does not match loaded 28-day prior window maturity"
                        )
                    causal_max_maturity = max(origin_label_maturity, prior_maturity)
                    if feature_snapshot_time < causal_max_maturity:
                        raise ForecastHorizonContractError(
                            "feature_snapshot_time cannot precede prior_feature_maturity_time or label_maturity_time"
                        )
                else:
                    causal_max_maturity = max([origin_label_maturity, *loaded_prior_maturities])
                correction_explains_origin = (
                    label_maturity_time >= horizon_calendar_end
                    and feature_snapshot_time <= causal_max_maturity
                )
                if label_maturity_time <= prediction_origin_time:
                    if correction_explains_origin and policy is HistoricalCorrectionPolicy.FAIL_BATCH:
                        raise ForecastHorizonContractError(
                            "horizon label maturity cannot precede prediction origin"
                        )
                    if not correction_explains_origin:
                        if label_maturity_time < prediction_origin_time:
                            raise ForecastHorizonContractError(
                                "horizon label maturity cannot precede prediction origin"
                            )
                        # An origin exactly at label maturity that no correction
                        # explains is kept so the release holdout gate rejects it
                        # as an already-mature label; it is never silently dropped.
                    else:
                        excluded_samples.append(
                            ExcludedForecastHorizonSample(
                                entity_id=entity_id,
                                tenant_id=tenant_id,
                                store_id=store_id,
                                origin_date=origin_date,
                                horizon_weeks=horizon_weeks,
                                feature_snapshot_time=feature_snapshot_time,
                                prediction_origin_time=prediction_origin_time,
                                label_maturity_time=label_maturity_time,
                                reason=HISTORICAL_CORRECTION_EXCLUSION_REASON,
                            )
                        )
                        continue
                if label_maturity_time > horizon_window_end:
                    if policy is HistoricalCorrectionPolicy.FAIL_BATCH:
                        raise ForecastHorizonContractError(
                            "horizon label maturity cannot exceed declared horizon observation window"
                        )
                    if store_has_normal_maturity_day:
                        excluded_samples.append(
                            ExcludedForecastHorizonSample(
                                entity_id=entity_id,
                                tenant_id=tenant_id,
                                store_id=store_id,
                                origin_date=origin_date,
                                horizon_weeks=horizon_weeks,
                                feature_snapshot_time=feature_snapshot_time,
                                prediction_origin_time=prediction_origin_time,
                                label_maturity_time=label_maturity_time,
                                reason=HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON,
                            )
                        )
                        continue
                window_source_ids: set[str] = set()
                for row in window:
                    row_source_ids = _source_ids(row.get("source_snapshot_ids"))
                    if not row_source_ids:
                        raise ForecastHorizonContractError(
                            "forecast horizon labels require source snapshot lineage"
                        )
                    window_source_ids.update(row_source_ids)
                source_snapshot_ids = sorted(window_source_ids)
                expanded.append(
                    {
                        **origin,
                        "entity_id": entity_id,
                        "feature_snapshot_time": feature_snapshot_time,
                        "prediction_origin_time": prediction_origin_time,
                        "label_maturity_time": label_maturity_time,
                        "daily_net_revenue": fmean(revenues),
                        "horizon_weeks": horizon_weeks,
                        "source_snapshot_ids": source_snapshot_ids,
                    }
                )
    if not expanded and not excluded_samples:
        raise ForecastHorizonContractError(
            "daily forecast rows do not contain a complete canonical horizon window"
        )
    # When the correction policy excluded every complete origin, the result
    # still carries the affected-origin receipts with zero admitted rows so a
    # readback can report them; ``expand_forecast_horizon_rows`` (the training
    # entry) refuses that result.
    return ForecastHorizonExpansionResult(
        rows=tuple(
            sorted(
                expanded,
                key=lambda row: (
                    _date(row["date"]),
                    str(row["tenant_id"]),
                    str(row["store_id"]),
                    int(row["horizon_weeks"]),
                ),
            )
        ),
        excluded_samples=tuple(
            sorted(
                excluded_samples,
                key=lambda sample: (
                    sample.origin_date,
                    sample.tenant_id,
                    sample.store_id,
                    sample.horizon_weeks,
                ),
            )
        ),
        policy=policy,
    )


def expand_forecast_horizon_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    historical_correction_policy: HistoricalCorrectionPolicy = (
        HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
    ),
) -> tuple[dict[str, Any], ...]:
    result = expand_forecast_horizon_samples(
        rows,
        historical_correction_policy=historical_correction_policy,
    )
    rejection = result.training_rejection_reason()
    if rejection is not None:
        raise ForecastHorizonContractError(rejection)
    return result.rows


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        raise ForecastHorizonContractError("forecast daily row date is required")
    return date.fromisoformat(str(value))


def _datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif value in (None, ""):
        raise ForecastHorizonContractError("forecast horizon row requires timestamp lineage")
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _finite_revenue(value: Any) -> float:
    if value is None or isinstance(value, bool):
        raise ForecastHorizonContractError("forecast horizon revenue must be finite")
    try:
        revenue = float(value)
    except (TypeError, ValueError) as exc:
        raise ForecastHorizonContractError("forecast horizon revenue must be finite") from exc
    if revenue != revenue or revenue in {float("inf"), float("-inf")}:
        raise ForecastHorizonContractError("forecast horizon revenue must be finite")
    return revenue


def _source_ids(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, UUID)):
        normalized = str(value).strip()
        return (normalized,) if normalized else ()
    if isinstance(value, (bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise ForecastHorizonContractError(
            "forecast horizon labels require source snapshot lineage"
        )
    normalized_ids: list[str] = []
    for item in value:
        if not isinstance(item, (str, UUID)):
            raise ForecastHorizonContractError(
                "forecast horizon labels require source snapshot lineage"
            )
        normalized = str(item).strip()
        if not normalized:
            raise ForecastHorizonContractError(
                "forecast horizon labels require source snapshot lineage"
            )
        normalized_ids.append(normalized)
    return tuple(normalized_ids)


__all__ = [
    "HISTORICAL_CORRECTION_EXCLUSION_REASON",
    "HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON",
    "ExcludedForecastHorizonSample",
    "ForecastHorizonContractError",
    "ForecastHorizonExpansionResult",
    "HistoricalCorrectionPolicy",
    "expand_forecast_horizon_rows",
    "expand_forecast_horizon_samples",
]
