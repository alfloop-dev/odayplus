"""SiteScore opening outcome M6/M12 inventory coverage calibration benchmark and Gate 2 receipt."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

_DATETIME_TYPE = datetime

from models.shared_ml.model_card import ModelCard, ModelCardApproval, ModelRiskLevel
from models.sitescore.prediction_source import _is_valid_prediction_value

ACTIVATION_THRESHOLD = 200
MIN_COVERAGE_THRESHOLD = 0.70
MAX_MAE_THRESHOLD = 0.25
GATE2_RECEIPT_SCHEMA_VERSION = 1
GATE2_RECEIPT_KIND = "sitescore-opening-outcome-gate2-receipt"
CANONICAL_INVENTORY_VERSION = "candidate-site-view-v2"
CANONICAL_SOURCE_CONTRACT = f"model_ready.candidate_site_view@{CANONICAL_INVENTORY_VERSION}"
CANONICAL_CANDIDATE_SITE_VIEW_COLUMNS = (
    "entity_id",
    "store_id",
    "target_format_code",
    "opened_on",
    "is_training_eligible",
    "realized_90d_net_revenue",
    "label_maturity_time",
    "label_horizon_days",
    "data_quality_score",
    "exclusion_reason",
)
# Outcome-backfill columns that candidate_site_view may not expose yet.
_BACKFILL_VIEW_COLUMNS = (
    ("realized_180d_net_revenue", "double precision"),
    ("realized_365d_net_revenue", "double precision"),
    ("label_covered_days", "integer"),
    ("m6_days", "integer"),
    ("m12_days", "integer"),
    # Age, window and coverage evidence the evaluator can refuse a row on. Coverage flags stay
    # tri-state: false refuses the horizon, NULL means the source reported nothing.
    ("90d_days", "integer"),
    ("store_age_days", "integer"),
    ("90d_covered", "boolean"),
    ("m6_covered", "boolean"),
    ("m12_covered", "boolean"),
)
_PREDICTION_COLUMNS = (
    ("prediction_as_of", "date"),
    ("model_version", "text"),
    ("horizon_code", "text"),
    ("predicted_revenue", "double precision"),
    ("p10", "double precision"),
    ("p90", "double precision"),
    ("p50", "double precision"),
    ("dataset_snapshot_id", "text"),
    ("artifact_lineage_id", "text"),
)


def build_discovery_inventory_sql(*, has_predictions_table: bool = False) -> str:
    """Build the one query used by both the PostgreSQL inventory and the handback contract.

    Backfill columns are read through to_jsonb so the same text runs before and after the view
    gains them: a missing column reads as NULL and a backfilled one is picked up. A missing table
    cannot be referenced that way, so predictions are NULL unless the table exists.

    The predictions join returns one row per stored horizon, which is the shape the prediction-source
    receipt attests row by row. The evaluator verifies that shape, then folds it back to one row per store.
    """
    select_cols = [f"c.{col}" for col in CANONICAL_CANDIDATE_SITE_VIEW_COLUMNS]
    select_cols += [
        f"(to_jsonb(c) ->> '{col}')::{pg_type} AS " + (col if col.isidentifier() else f'"{col}"')
        for col, pg_type in _BACKFILL_VIEW_COLUMNS
    ]
    join_sql = ""
    if has_predictions_table:
        select_cols += [f"p.{col}" for col, _ in _PREDICTION_COLUMNS]
        join_sql = (
            " LEFT JOIN model_ready.sitescore_predictions p"
            " ON (c.entity_id = p.entity_id OR c.store_id = p.store_id)"
            " AND c.opened_on = p.prediction_as_of"
            f" AND p.model_version = '{CANONICAL_INVENTORY_VERSION}'"
        )
    else:
        select_cols += [f"NULL::{pg_type} AS {col}" for col, pg_type in _PREDICTION_COLUMNS]
    return f"SELECT {', '.join(select_cols)} FROM model_ready.candidate_site_view c{join_sql};"


CANONICAL_DISCOVERY_INVENTORY_SQL = build_discovery_inventory_sql()

# Observed-day counts: how many days of the store's history a source actually covered.
# candidate_site_view derives label_covered_days from closed order-day partitions, and
# get_days_elapsed lets m6_days / m12_days limit, never extend, the observed store age.
_OBSERVED_WINDOW_FIELDS = ("90d_days", "label_covered_days", "m6_days", "m12_days")
# Nominal horizon: candidate_site_view emits the constant 90::integer AS label_horizon_days, so it
# names the label's target window and proves coverage only together with data_quality_score = 1.0.
# A horizon longer than the store's life is still a contradiction.
_NOMINAL_WINDOW_FIELD = "label_horizon_days"
MATURITY_90D_DEFINITION = (
    "realized_90d_net_revenue IS NOT NULL AND realized_90d_net_revenue >= 0 "
    "AND (label_maturity_time IS NOT PROVIDED OR (observed_at - observable_age_days + 90d <= label_maturity_time <= observed_at)) "
    "AND observable_age_days >= 90, where observable_age_days comes from opened_on (observed_at - opened_on) "
    "or store_age_days, at least one is required, and store_age_days must equal observed_at - opened_on when both are provided "
    "AND every provided window (90d_days, label_covered_days, label_horizon_days, m6_days, m12_days) "
    "is a finite number in [90, observable_age_days] "
    "AND complete 90d observation window proven by: "
    "(90d_days or label_covered_days) "
    "OR (canonical view data_quality_score == 1.0 AND label_horizon_days "
    "AND exclusion_reason != 'LABEL_90D_PARTITION_COVERAGE_INCOMPLETE') "
    "OR (m6_days >= min(180, observable_age_days) or m12_days >= min(365, observable_age_days), "
    "with neither m6_covered nor m12_covered set to False) "
    "AND 90d_covered is not False; "
    "store_age_days or opened_on alone never proves a complete 90d window, and a window alone never proves store age; "
    "each source row counts once and only a 90d prediction is matched to the 90d label; "
    "contradictory windows exceeding observable period, invalid bounds, dates, or label_maturity_time reject maturity"
)


def compute_population_aggregate_digest(
    mature_population_digest: str | None,
    mature_label_count: int,
    matched_prediction_count: int,
    realized_revenue_sum: float | Fraction,
    matched_mean_y: float | Fraction,
    unmatched_mean_y: float | Fraction,
) -> str:
    """Compute cryptographic hash binding mature/unmatched population aggregates to source records digest."""
    pop_dig = mature_population_digest or "UNAVAILABLE"
    rev_sum_2d = _round_exact_decimal(realized_revenue_sum, 2)
    matched_2d = _round_exact_decimal(matched_mean_y, 2)
    unmatched_2d = _round_exact_decimal(unmatched_mean_y, 2)
    payload = f"{pop_dig}:{mature_label_count}:{matched_prediction_count}:{rev_sum_2d:.2f}:{matched_2d:.2f}:{unmatched_2d:.2f}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_valid_sha256_hex(val: Any) -> bool:
    """Check if value is a valid 64-character hexadecimal SHA256 string."""
    if not isinstance(val, str) or len(val) != 64:
        return False
    try:
        int(val, 16)
        return True
    except ValueError:
        return False


def _is_finite_float(val: Any) -> bool:
    """Check if value is a finite float (not None, bool, NaN, inf, or -inf)."""
    if val is None or isinstance(val, bool):
        return False
    try:
        f = float(val)
        return math.isfinite(f)
    except (ValueError, TypeError):
        return False


def _to_exact_decimal_fraction(val: Any) -> Fraction | None:
    """Convert a finite numeric value to an exact Fraction preserving decimal inputs."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Fraction):
        return val
    if not _is_finite_float(val):
        return None
    if isinstance(val, int):
        return Fraction(val)
    if isinstance(val, Decimal):
        return Fraction(val)
    if isinstance(val, float):
        return Fraction(Decimal(str(val)))
    if isinstance(val, str):
        try:
            return Fraction(Decimal(val.strip()))
        except InvalidOperation:
            return Fraction(Decimal(str(float(val))))
    return Fraction(Decimal(str(float(val))))


def _round_exact_decimal(val: float | Fraction, ndigits: int) -> float:
    """Round a float or exact Fraction using decimal representation rather than binary float noise."""
    exact = _to_exact_decimal_fraction(val)
    if exact is None:
        return round(float(val), ndigits)
    return float(round(exact, ndigits))


def _sum_exact_decimal_values(values: Sequence[Any]) -> Fraction:
    """Sum numeric values as exact decimal Fractions."""
    total = Fraction(0)
    for value in values:
        exact = _to_exact_decimal_fraction(value)
        if exact is not None:
            total += exact
    return total


@dataclass(frozen=True)
class _ExactMaeMetrics:
    """Exact matched-population sums; MAE, mean and ratio are always derived, never stored."""

    count: int
    abs_error_sum: Fraction
    realized_revenue_sum: Fraction

    @property
    def mae_exact(self) -> Fraction | None:
        return self.abs_error_sum / self.count if self.count else None

    @property
    def mean_y_exact(self) -> Fraction:
        return self.realized_revenue_sum / self.count if self.count else Fraction(0)

    @property
    def normalized_mae_exact(self) -> Fraction:
        if self.realized_revenue_sum > 0:
            return self.abs_error_sum / self.realized_revenue_sum
        return Fraction(0) if self.abs_error_sum == 0 else Fraction(999)

    @property
    def mean_y(self) -> float:
        return float(self.mean_y_exact)

    @property
    def normalized_mae(self) -> float:
        return float(self.normalized_mae_exact)


def _compute_exact_mae_metrics(pairs: Sequence[tuple[Any, Any]]) -> _ExactMaeMetrics:
    """Sum absolute errors and realized revenue as exact rationals preserving decimal precision."""
    abs_error_sum = Fraction(0)
    y_true_sum = Fraction(0)
    count = 0
    for y_true_raw, y_pred_raw in pairs:
        y_pred_exact = _to_exact_decimal_fraction(y_pred_raw)
        if y_pred_exact is None:
            continue
        if y_true_raw is None:
            y_true_exact = Fraction(0)
        else:
            y_true_exact = _to_exact_decimal_fraction(y_true_raw)
            if y_true_exact is None:
                continue
        abs_error_sum += abs(y_true_exact - y_pred_exact)
        y_true_sum += y_true_exact
        count += 1
    return _ExactMaeMetrics(count, abs_error_sum, y_true_sum)


_EXACT_SUM_PATTERN = re.compile(r"(?:0|[1-9][0-9]*)(?:/[1-9][0-9]*)?")


@dataclass(frozen=True)
class _ExactMaeEvidence:
    """Unrounded sums behind every MAE and revenue figure that a Gate 2 receipt displays."""

    matched_90d: _ExactMaeMetrics
    m6: _ExactMaeMetrics
    m12: _ExactMaeMetrics
    unmatched_revenue_sum: Fraction
    segments: dict[str, _ExactMaeMetrics]

    @property
    def realized_revenue_sum(self) -> Fraction:
        return self.matched_90d.realized_revenue_sum + self.unmatched_revenue_sum

    def to_payload(self) -> dict[str, Any]:
        """Serialize sums as canonical "n" or "n/d" strings so JSON cannot round them."""

        def _sums(metrics: _ExactMaeMetrics) -> dict[str, Any]:
            return {
                "matched_count": metrics.count,
                "abs_error_sum": str(metrics.abs_error_sum),
                "realized_revenue_sum": str(metrics.realized_revenue_sum),
            }

        return {
            "matched_90d": _sums(self.matched_90d),
            "m6": _sums(self.m6),
            "m12": _sums(self.m12),
            "unmatched_revenue_sum": str(self.unmatched_revenue_sum),
            "segments": {value: _sums(metrics) for value, metrics in self.segments.items()},
        }

    @classmethod
    def from_payload(cls, payload: Any) -> _ExactMaeEvidence:
        """Parse receipt evidence, raising ValueError on anything but the canonical form."""

        def _mapping(raw: Any, keys: set[str] | None, path: str) -> dict[str, Any]:
            if not isinstance(raw, dict) or (keys is not None and set(raw) != keys):
                raise ValueError(f"{path} must be an object" + (f" with keys {sorted(keys)}" if keys else ""))
            return raw

        def _sum(raw: Any, path: str) -> Fraction:
            if isinstance(raw, str) and _EXACT_SUM_PATTERN.fullmatch(raw):
                value = Fraction(raw)
                if str(value) == raw:
                    return value
            raise ValueError(f"{path} must be a non-negative reduced integer or fraction string")

        def _sums(raw: Any, path: str) -> _ExactMaeMetrics:
            raw = _mapping(raw, {"matched_count", "abs_error_sum", "realized_revenue_sum"}, path)
            count = raw["matched_count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError(f"{path}.matched_count must be a non-negative integer")
            metrics = _ExactMaeMetrics(
                count,
                _sum(raw["abs_error_sum"], f"{path}.abs_error_sum"),
                _sum(raw["realized_revenue_sum"], f"{path}.realized_revenue_sum"),
            )
            if count == 0 and (metrics.abs_error_sum or metrics.realized_revenue_sum):
                raise ValueError(f"{path} sums must be 0 when matched_count is 0")
            return metrics

        body = _mapping(payload, {"matched_90d", "m6", "m12", "unmatched_revenue_sum", "segments"}, "evidence")
        return cls(
            matched_90d=_sums(body["matched_90d"], "matched_90d"),
            m6=_sums(body["m6"], "m6"),
            m12=_sums(body["m12"], "m12"),
            unmatched_revenue_sum=_sum(body["unmatched_revenue_sum"], "unmatched_revenue_sum"),
            segments={
                value: _sums(raw, f"segments[{value!r}]")
                for value, raw in _mapping(body["segments"], None, "segments").items()
            },
        )

    def calibration_display(self) -> dict[str, Any]:
        """Return the rounded calibration_summary fields derived from the matched sums."""
        horizons = (("90d", self.matched_90d), ("m6", self.m6), ("m12", self.m12))
        display: dict[str, Any] = {
            f"measured_{name}_mae": _round_exact_decimal(metrics.mae_exact, 2) if metrics.mae_exact is not None else None
            for name, metrics in horizons
        }
        display["matched_prediction_count"] = self.matched_90d.count
        for name, metrics in horizons[1:]:
            display[f"{name}_matched_prediction_count"] = metrics.count
            display[f"{name}_normalized_mae"] = _round_exact_decimal(metrics.normalized_mae_exact, 4)
        return display

    def display_drifts(self, summary: dict[str, Any], mature_count: int) -> list[str]:
        """List every displayed figure that these sums do not reproduce exactly."""
        unmatched_count = mature_count - self.matched_90d.count
        if unmatched_count < 0 or (unmatched_count == 0 and self.unmatched_revenue_sum):
            return ["exact_mae_evidence matched and unmatched population does not fit mature_label_count"]

        errors: list[str] = []

        def _compare(path: str, declared: Any, expected: Any) -> None:
            if declared != expected:
                errors.append(f"{path} ({declared!r}) drifts from exact_mae_evidence ({expected!r})")

        total = self.realized_revenue_sum
        unmatched_mean = self.unmatched_revenue_sum / unmatched_count if unmatched_count else Fraction(0)
        for key, exact, ndigits in (
            ("matched_mean_y", self.matched_90d.mean_y_exact, 2),
            ("unmatched_mean_y", unmatched_mean, 2),
            ("realized_revenue_sum", total, 2),
            ("mean_realized_revenue", total / mature_count if mature_count else Fraction(0), 2),
            ("normalized_mae", self.matched_90d.normalized_mae_exact, 4),
        ):
            _compare(f"summary.{key}", summary.get(key), _round_exact_decimal(exact, ndigits))
        _compare("summary.matched_prediction_count", summary.get("matched_prediction_count"), self.matched_90d.count)

        calibration = summary.get("calibration_summary")
        if isinstance(calibration, dict):
            for key, expected in self.calibration_display().items():
                _compare(f"summary.calibration_summary.{key}", calibration.get(key), expected)

        declared_segments = summary.get("segment_metrics")
        seen: list[str] = []
        for segment in declared_segments if isinstance(declared_segments, (list, tuple)) else ():
            displayed = segment.get("metrics") if isinstance(segment, dict) else None
            record_count = segment.get("record_count") if isinstance(segment, dict) else None
            if not isinstance(displayed, dict) or not isinstance(record_count, int) or record_count <= 0:
                continue  # already rejected by the segment structure checks
            value = str(segment.get("segment_value"))
            path = f"summary.segment_metrics {value!r}"
            metrics = self.segments.get(value) if segment.get("segment_name") == "target_format_code" else None
            if metrics is None:
                errors.append(f"{path} has no exact_mae_evidence")
                continue
            seen.append(value)
            mae = _round_exact_decimal(metrics.mae_exact, 2) if metrics.mae_exact is not None else 0.0
            _compare(f"{path} mae", displayed.get("mae"), mae)
            _compare(
                f"{path} prediction_coverage",
                displayed.get("prediction_coverage"),
                round(metrics.count / record_count, 4),
            )
        if sorted(seen) != sorted(self.segments):
            errors.append("exact_mae_evidence segments do not match summary.segment_metrics")
        for attr in ("count", "abs_error_sum", "realized_revenue_sum"):
            if sum(getattr(metrics, attr) for metrics in self.segments.values()) != getattr(self.matched_90d, attr):
                errors.append(f"exact_mae_evidence segment {attr} does not add up to matched_90d")
        return errors


def _is_strictly_eligible(r: dict[str, Any]) -> bool:
    """Check if record is strictly eligible (is_training_eligible or eligible is strictly boolean True).

    Rejects strings (e.g. "true", "false"), numbers (1, 0), containers, and conflicting dual fields.
    """
    has_field = False
    el1 = r.get("is_training_eligible")
    el2 = r.get("eligible")

    val1: bool | None = None
    if "is_training_eligible" in r:
        if type(el1) is not bool:
            return False
        val1 = el1
        has_field = True

    val2: bool | None = None
    if "eligible" in r:
        if type(el2) is not bool:
            return False
        val2 = el2
        has_field = True

    if not has_field:
        return False

    if val1 is not None and val2 is not None:
        if val1 != val2:
            return False
        return val1 is True

    if val1 is not None:
        return val1 is True
    if val2 is not None:
        return val2 is True

    return False


def _is_valid_realized_outcome(val: Any) -> bool:
    """Check if a realized outcome value is finite and >= 0.0.

    Negative-value policy:
    Legitimate zero net revenue outcomes (val == 0.0 or val >= 0.0) are valid mature labels.
    Negative or non-finite values represent corrupted/unverified net revenue data and are excluded.
    """
    if not _is_finite_float(val):
        return False
    return float(val) >= 0.0


def _to_utc_date(val: Any) -> date | None:
    """Convert a date, datetime, or ISO string to a UTC calendar date for timezone-aware inputs."""
    if isinstance(val, _DATETIME_TYPE):
        return (val.astimezone(UTC) if val.tzinfo is not None else val).date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        try:
            parsed = _DATETIME_TYPE.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed).date()
    return None


def _to_utc_datetime(val: Any) -> datetime | None:
    """Convert a timezone-aware datetime or ISO-8601 string to a UTC datetime."""
    if isinstance(val, _DATETIME_TYPE):
        return val.astimezone(UTC) if val.tzinfo is not None else None
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            parsed = _DATETIME_TYPE.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    return None


def _is_missing_opened_on(val: Any) -> bool:
    """Return True when opened_on is absent or canonical empty-string missing."""
    return val is None or (isinstance(val, str) and val == "")


def _to_calendar_date(val: Any) -> date | None:
    """Extract the authoritative calendar date without shifting timezone-aware inputs."""
    if isinstance(val, _DATETIME_TYPE):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            return _DATETIME_TYPE.fromisoformat(stripped.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def _parse_optional_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError):
        return None


def _parse_optional_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        return int(val)
    except (ValueError, TypeError):
        return None


def _normalize_evidence_number(val: Any, parse: Callable[[Any], Any]) -> Any:
    """Convert a lossless numeric value, else keep it raw so the evaluator rejects it instead of seeing "missing"."""
    parsed = parse(val)
    return parsed if parsed is not None and parsed == val else val


def _serialize_maturity_time(val: Any) -> Any:
    if isinstance(val, _DATETIME_TYPE):
        if val.tzinfo is not None:
            return val.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return val.isoformat()
    return val


def _normalize_amount(val: Any) -> Any:
    """Convert a finite amount to float unless that would change its decimal value."""
    parsed = _parse_optional_float(val)
    if parsed is None or isinstance(val, float):
        return parsed
    if isinstance(val, int):
        return parsed if parsed == val else val
    return parsed if _to_exact_decimal_fraction(val) == _to_exact_decimal_fraction(parsed) else val


# Accepted spellings of each horizon outcome, canonical view column first.
_M6_OUTCOME_KEYS = ("realized_180d_net_revenue", "realized_m6_net_revenue", "m6_outcome", "realized_m6_revenue")
_M12_OUTCOME_KEYS = ("realized_365d_net_revenue", "realized_m12_net_revenue", "m12_outcome", "realized_m12_revenue")


def normalize_candidate_site_inventory_row(row_map: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a view, handback or caller row without mutating eligibility or synthesizing 90d_days.

    This is the only reading of a source row: the evaluator applies it to every input, so the runner
    and the receipt verifier cannot interpret the same row differently. It is idempotent.
    """
    m6_rev = next((row_map[key] for key in _M6_OUTCOME_KEYS if row_map.get(key) is not None), None)
    m12_rev = next((row_map[key] for key in _M12_OUTCOME_KEYS if row_map.get(key) is not None), None)
    opened_on = row_map.get("opened_on")
    record: dict[str, Any] = {
        "entity_id": str(row_map["entity_id"]) if row_map.get("entity_id") is not None else "",
        "store_id": str(row_map["store_id"]) if row_map.get("store_id") is not None else "",
        "target_format_code": (
            str(row_map["target_format_code"])
            if row_map.get("target_format_code") is not None
            else None
        ),
        # A value that is not a date stays raw so it is refused, not read as missing or reparsed.
        "opened_on": str(opened_on) if isinstance(opened_on, (date, _DATETIME_TYPE)) else opened_on,
        "realized_90d_net_revenue": _normalize_amount(row_map.get("realized_90d_net_revenue")),
        "realized_m6_net_revenue": _normalize_amount(m6_rev),
        "realized_m12_net_revenue": _normalize_amount(m12_rev),
        "prediction_as_of": (
            str(row_map["prediction_as_of"])
            if row_map.get("prediction_as_of") is not None
            else None
        ),
        "model_version": (
            str(row_map["model_version"])
            if row_map.get("model_version") is not None
            else None
        ),
        "horizon_code": str(row_map["horizon_code"]) if row_map.get("horizon_code") else "90d",
        **{
            key: _normalize_amount(row_map.get(key))
            for key in ("predicted_revenue", "predicted_m6_revenue", "predicted_m12_revenue", "p10", "p90", "p50")
        },
        "dataset_snapshot_id": (
            str(row_map["dataset_snapshot_id"])
            if row_map.get("dataset_snapshot_id") is not None
            else None
        ),
        "artifact_lineage_id": (
            str(row_map["artifact_lineage_id"])
            if row_map.get("artifact_lineage_id") is not None
            else None
        ),
    }
    if "is_training_eligible" in row_map:
        record["is_training_eligible"] = row_map["is_training_eligible"]
    if "eligible" in row_map:
        record["eligible"] = row_map["eligible"]
    if "label_maturity_time" in row_map:
        record["label_maturity_time"] = _serialize_maturity_time(row_map["label_maturity_time"])
    if "label_horizon_days" in row_map:
        record["label_horizon_days"] = _normalize_evidence_number(row_map["label_horizon_days"], _parse_optional_int)
    if "data_quality_score" in row_map:
        record["data_quality_score"] = _normalize_evidence_number(row_map["data_quality_score"], _parse_optional_float)
    if "exclusion_reason" in row_map:
        record["exclusion_reason"] = (
            str(row_map["exclusion_reason"])
            if row_map["exclusion_reason"] is not None
            else None
        )
    for int_key in (*_OBSERVED_WINDOW_FIELDS, "store_age_days"):
        if row_map.get(int_key) is not None:
            record[int_key] = _normalize_evidence_number(row_map[int_key], _parse_optional_int)
    for cov_key in ("90d_covered", "m6_covered", "m12_covered"):
        if cov_key in row_map and row_map[cov_key] is not None:
            record[cov_key] = row_map[cov_key]
    return record


def _read_source_rows(
    records: Sequence[Mapping[str, Any]], prediction_receipt: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Normalize every row, taking a prediction receipt attached to any row when none is given."""
    if prediction_receipt is None:
        prediction_receipt = next((r["_prediction_receipt"] for r in records if r.get("_prediction_receipt")), None)
    return [normalize_candidate_site_inventory_row(r) for r in records], prediction_receipt


def _canonical_age_evidence_value(val: Any) -> Any:
    """Keep age evidence JSON-safe without dropping non-finite or unparsed inputs."""
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else repr(val)
    return repr(val)


_ROW_PREDICTION_FIELDS = (
    *(column for column, _ in _PREDICTION_COLUMNS), "predicted_m6_revenue", "predicted_m12_revenue",
)
_INTERVAL_FIELDS = ("predicted_revenue", "p10", "p90", "p50")
_90D_HORIZON_CODES = ("90d",)
_M6_HORIZON_CODES = ("M6", "180d")
_M12_HORIZON_CODES = ("M12", "365d")


def _source_row_key(r: Mapping[str, Any], idx: int) -> str:
    """Identify the source row (one store outcome) that a predictions-join row repeats.

    Rows of one store that differ only in prediction columns are the same source row, repeated once per
    prediction horizon by the predictions join.
    """
    source = {key: val for key, val in r.items() if key not in _ROW_PREDICTION_FIELDS}
    key = json.dumps(source, sort_keys=True, default=repr)
    # Without an identity there is nothing to say two equal rows are the same store.
    return key if r.get("store_id") or r.get("entity_id") else f"{key}#{idx}"


def _fold_predictions_by_source_row(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return one row per source row (see _source_row_key), each stored prediction on its own horizon.

    Afterwards predicted_revenue and its interval are the 90d prediction and
    predicted_m6_revenue / predicted_m12_revenue the longer horizons. Two different predictions for one
    horizon leave it unmatched, because choosing one would depend on row order. The result is sorted by
    content, so no later step can depend on row order either.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for idx, r in enumerate(records):
        groups.setdefault(_source_row_key(r, idx), []).append(r)

    def _only(values: list[Any]) -> Any:
        present = [val for val in values if val is not None]
        return present[0] if present and all(val == present[0] for val in present) else None

    folded = []
    for rows in groups.values():
        intervals = [
            tuple(r[field_name] for field_name in _INTERVAL_FIELDS)
            for r in rows if r["horizon_code"] in _90D_HORIZON_CODES
        ]
        interval = _only([values if any(val is not None for val in values) else None for values in intervals])
        row = dict(rows[0], **dict(zip(_INTERVAL_FIELDS, interval or (None,) * len(_INTERVAL_FIELDS), strict=True)))
        row["horizon_code"] = "90d"
        for field_name, codes in (
            ("predicted_m6_revenue", _M6_HORIZON_CODES), ("predicted_m12_revenue", _M12_HORIZON_CODES),
        ):
            row[field_name] = _only(
                [r[field_name] for r in rows] + [r["predicted_revenue"] for r in rows if r["horizon_code"] in codes]
            )
        folded.append(row)
    return sorted(folded, key=lambda r: json.dumps(r, sort_keys=True, default=repr))


def _build_canonical_manifest_record(r: dict[str, Any], m6_days: int | None, m12_days: int | None) -> list[Any]:
    """Canonicalize complete evidence-bearing row schema for dataset manifest integrity."""
    identity = str(r.get("store_id") or r.get("entity_id") or "")
    eligible = bool(_is_strictly_eligible(r))
    opened_on = str(r.get("opened_on") or "")
    m6_cov = _canonical_age_evidence_value(r.get("m6_covered"))
    m12_cov = _canonical_age_evidence_value(r.get("m12_covered"))

    r90 = float(r["realized_90d_net_revenue"]) if _is_valid_realized_outcome(r.get("realized_90d_net_revenue")) else None

    m6_val = r["realized_m6_net_revenue"]
    rm6 = float(m6_val) if _is_valid_realized_outcome(m6_val) else None

    m12_val = r["realized_m12_net_revenue"]
    rm12 = float(m12_val) if _is_valid_realized_outcome(m12_val) else None

    pred, p10, p90, pred_m6, pred_m12 = (
        float(r[key]) if r[key] is not None else None
        for key in ("predicted_revenue", "p10", "p90", "predicted_m6_revenue", "predicted_m12_revenue")
    )
    fmt = str(r["target_format_code"] or "UNKNOWN")

    # Keep source bounds as well as effective days: min() must not erase evidence
    # when a different bound caps maturity (or when all bounds are invalid).
    age_evidence = {
        key: _canonical_age_evidence_value(r[key])
        for key in (*_OBSERVED_WINDOW_FIELDS, "store_age_days")
        if r.get(key) is not None  # SQL NULL and an absent key are the same missing evidence
    }
    if "label_maturity_time" in r:
        maturity_dt = _to_utc_datetime(r["label_maturity_time"])
        age_evidence["label_maturity_time"] = (
            maturity_dt.isoformat().replace("+00:00", "Z")
            if maturity_dt is not None
            else _canonical_age_evidence_value(r["label_maturity_time"])
        )
    if "label_horizon_days" in r and r["label_horizon_days"] is not None:
        raw_horizon = r["label_horizon_days"]
        if isinstance(raw_horizon, (int, float)) and _is_finite_float(raw_horizon) and float(raw_horizon).is_integer():
            age_evidence["label_horizon_days"] = int(raw_horizon)
        else:
            age_evidence["label_horizon_days"] = _canonical_age_evidence_value(raw_horizon)
    if "data_quality_score" in r and r["data_quality_score"] is not None:
        raw_dqs = r["data_quality_score"]
        if isinstance(raw_dqs, (int, float)) and _is_finite_float(raw_dqs):
            age_evidence["data_quality_score"] = float(raw_dqs)
        else:
            age_evidence["data_quality_score"] = _canonical_age_evidence_value(raw_dqs)
    if r.get("exclusion_reason") is not None:
        age_evidence["exclusion_reason"] = _canonical_age_evidence_value(r["exclusion_reason"])
    if "90d_covered" in r and r["90d_covered"] is not None:
        age_evidence["90d_covered"] = _canonical_age_evidence_value(r["90d_covered"])
    return [identity, eligible, opened_on, m6_days, m12_days, m6_cov, m12_cov, r90, rm6, rm12, pred, p10, p90, pred_m6, pred_m12, fmt, age_evidence]


@dataclass(frozen=True)
class _Gate2ThresholdEvaluation:
    """Shared Gate 2 threshold evaluation, reason code, and handback reasons."""

    labels_sufficient: bool
    pred_90d_passed: bool
    m6_pred_cov_passed: bool
    m12_pred_cov_passed: bool
    pred_cov_passed: bool
    m6_cov_passed: bool
    m12_cov_passed: bool
    bounds_cov_passed: bool
    p80_cov_passed: bool
    coverage_passed: bool
    mae_90d_passed: bool
    m6_mae_passed: bool
    m12_mae_passed: bool
    mae_passed: bool
    gate2_passed: bool
    reason_code: str
    threshold_reasons: tuple[str, ...]


def _evaluate_gate2_thresholds(
    *,
    provenance: str | None,
    lineage_governed: bool,
    mature_label_count: int | None,
    m6_mature_count: int | None,
    m12_mature_count: int | None,
    prediction_coverage_ratio: float | Fraction | None,
    m6_prediction_coverage_ratio: float | Fraction | None,
    m12_prediction_coverage_ratio: float | Fraction | None,
    m6_coverage_ratio: float | Fraction | None,
    m12_coverage_ratio: float | Fraction | None,
    interval_bounds_coverage_ratio: float | Fraction | None,
    p80_coverage: float | Fraction | None,
    normalized_mae: float | Fraction | None,
    m6_normalized_mae: float | Fraction | None,
    m12_normalized_mae: float | Fraction | None,
    activation_threshold: int = ACTIVATION_THRESHOLD,
    min_coverage_threshold: float | Fraction = MIN_COVERAGE_THRESHOLD,
    max_mae_threshold: float | Fraction = MAX_MAE_THRESHOLD,
) -> _Gate2ThresholdEvaluation:
    """Evaluate all Gate 2 thresholds from exact decimal/rational metrics and derive canonical reasons."""
    labels_sufficient = mature_label_count is not None and mature_label_count >= activation_threshold
    min_cov_exact = _to_exact_decimal_fraction(min_coverage_threshold)
    max_mae_exact = _to_exact_decimal_fraction(max_mae_threshold)

    def _meets_min_cov(val: float | Fraction | None) -> bool:
        val_exact = _to_exact_decimal_fraction(val)
        return val_exact is not None and min_cov_exact is not None and val_exact >= min_cov_exact

    def _meets_max_mae(val: float | Fraction | None) -> bool:
        val_exact = _to_exact_decimal_fraction(val)
        return val_exact is not None and max_mae_exact is not None and val_exact <= max_mae_exact

    pred_90d_passed = _meets_min_cov(prediction_coverage_ratio)
    m6_pred_cov_passed = (m6_mature_count is not None) and (
        m6_mature_count == 0 or _meets_min_cov(m6_prediction_coverage_ratio)
    )
    m12_pred_cov_passed = (m12_mature_count is not None) and (
        m12_mature_count == 0 or _meets_min_cov(m12_prediction_coverage_ratio)
    )
    pred_cov_passed = pred_90d_passed and m6_pred_cov_passed and m12_pred_cov_passed

    m6_cov_passed = _meets_min_cov(m6_coverage_ratio)
    m12_cov_passed = _meets_min_cov(m12_coverage_ratio)
    bounds_cov_passed = _meets_min_cov(interval_bounds_coverage_ratio)
    p80_cov_passed = _meets_min_cov(p80_coverage)
    coverage_passed = m6_cov_passed and m12_cov_passed and p80_cov_passed and pred_cov_passed

    mae_90d_passed = _meets_max_mae(normalized_mae)
    m6_mae_passed = (m6_mature_count is not None) and (
        m6_mature_count == 0 or _meets_max_mae(m6_normalized_mae)
    )
    m12_mae_passed = (m12_mature_count is not None) and (
        m12_mature_count == 0 or _meets_max_mae(m12_normalized_mae)
    )
    mae_passed = mae_90d_passed and m6_mae_passed and m12_mae_passed

    gate2_passed = (
        lineage_governed
        and labels_sufficient
        and coverage_passed
        and bounds_cov_passed
        and mae_passed
    )

    if provenance == "unreachable_db":
        reason_code = "DB_INVENTORY_UNREACHABLE"
    elif provenance == "no_source":
        reason_code = "NO_SOURCE_INVENTORY"
    elif provenance == "provided_records":
        reason_code = "UNAUTHENTICATED_PROVENANCE"
    elif not lineage_governed:
        reason_code = "MISSING_GOVERNED_LINEAGE"
    elif not labels_sufficient:
        reason_code = "MATURE_LABELS_BELOW_THRESHOLD"
    elif not pred_cov_passed:
        reason_code = "PREDICTION_EVIDENCE_MISSING"
    elif not m6_cov_passed or not m12_cov_passed:
        reason_code = "M6_M12_COVERAGE_INSUFFICIENT"
    elif not bounds_cov_passed:
        reason_code = "INTERVAL_BOUNDS_MISSING"
    elif not mae_passed:
        reason_code = "NORMALIZED_MAE_EXCEEDED"
    elif gate2_passed:
        reason_code = "GATE2_CRITERIA_MET"
    else:
        reason_code = "GOVERNED_DISABLED"

    reasons: list[str] = []
    if not labels_sufficient and mature_label_count is not None:
        reasons.append(
            f"Mature label count ({mature_label_count}) is below threshold ({activation_threshold})"
        )
    if not pred_90d_passed and prediction_coverage_ratio is not None:
        reasons.append(
            f"Prediction coverage ({float(prediction_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
        )
    if not m6_pred_cov_passed and m6_mature_count is not None:
        if _is_finite_float(m6_prediction_coverage_ratio):
            reasons.append(
                f"M6 prediction coverage ({float(m6_prediction_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
            )
        else:
            reasons.append(
                f"M6 prediction coverage (missing) is below threshold ({min_coverage_threshold:.1%})"
            )
    if not m12_pred_cov_passed and m12_mature_count is not None:
        if _is_finite_float(m12_prediction_coverage_ratio):
            reasons.append(
                f"M12 prediction coverage ({float(m12_prediction_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
            )
        else:
            reasons.append(
                f"M12 prediction coverage (missing) is below threshold ({min_coverage_threshold:.1%})"
            )
    if not m6_cov_passed and m6_coverage_ratio is not None:
        reasons.append(
            f"M6 horizon coverage ({float(m6_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
        )
    if not m12_cov_passed and m12_coverage_ratio is not None:
        reasons.append(
            f"M12 horizon coverage ({float(m12_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
        )
    if not bounds_cov_passed and interval_bounds_coverage_ratio is not None:
        reasons.append(
            f"Interval bounds coverage ({float(interval_bounds_coverage_ratio):.1%}) is below threshold ({min_coverage_threshold:.1%})"
        )
    if not p80_cov_passed and p80_coverage is not None:
        reasons.append(
            f"P80 coverage ({float(p80_coverage):.1%}) is below threshold ({min_coverage_threshold:.1%})"
        )
    if not mae_90d_passed and normalized_mae is not None:
        reasons.append(
            f"Normalized MAE ({float(normalized_mae):.3f}) exceeds maximum threshold ({max_mae_threshold:.3f})"
        )
    if not m6_mae_passed and m6_mature_count is not None:
        if _is_finite_float(m6_normalized_mae):
            reasons.append(
                f"M6 normalized MAE ({float(m6_normalized_mae):.3f}) exceeds maximum threshold ({max_mae_threshold:.3f})"
            )
        else:
            reasons.append(
                f"M6 normalized MAE (missing) exceeds maximum threshold ({max_mae_threshold:.3f})"
            )
    if not m12_mae_passed and m12_mature_count is not None:
        if _is_finite_float(m12_normalized_mae):
            reasons.append(
                f"M12 normalized MAE ({float(m12_normalized_mae):.3f}) exceeds maximum threshold ({max_mae_threshold:.3f})"
            )
        else:
            reasons.append(
                f"M12 normalized MAE (missing) exceeds maximum threshold ({max_mae_threshold:.3f})"
            )

    return _Gate2ThresholdEvaluation(
        labels_sufficient=labels_sufficient,
        pred_90d_passed=pred_90d_passed,
        m6_pred_cov_passed=m6_pred_cov_passed,
        m12_pred_cov_passed=m12_pred_cov_passed,
        pred_cov_passed=pred_cov_passed,
        m6_cov_passed=m6_cov_passed,
        m12_cov_passed=m12_cov_passed,
        bounds_cov_passed=bounds_cov_passed,
        p80_cov_passed=p80_cov_passed,
        coverage_passed=coverage_passed,
        mae_90d_passed=mae_90d_passed,
        m6_mae_passed=m6_mae_passed,
        m12_mae_passed=m12_mae_passed,
        mae_passed=mae_passed,
        gate2_passed=gate2_passed,
        reason_code=reason_code,
        threshold_reasons=tuple(reasons),
    )



@dataclass(frozen=True)
class SiteScoreOpeningOutcomeBenchmarkResult:
    observed_count: int
    eligible_count: int
    mature_label_count: int
    m6_coverage_ratio: float
    m12_coverage_ratio: float
    normalized_mae: float
    p80_coverage: float
    prediction_coverage_ratio: float = 0.0
    interval_bounds_coverage_ratio: float = 0.0
    matched_prediction_count: int = 0
    m6_mature_count: int = 0
    m12_mature_count: int = 0
    interval_bounds_count: int = 0
    in_p80_count: int = 0
    matched_mean_y: float = 0.0
    unmatched_mean_y: float = 0.0
    realized_revenue_sum: float = 0.0
    mean_realized_revenue: float = 0.0
    mature_population_digest: str = "UNAVAILABLE"
    population_aggregate_digest: str = "UNAVAILABLE"
    dataset_snapshot_id: str | None = None
    model_version: str | None = None
    artifact_lineage_id: str | None = None
    provenance: str = "no_source"
    db_error: str | None = None
    prediction_source_verified: bool = False
    prediction_receipt_hash: str | None = None
    activation_threshold: int = ACTIVATION_THRESHOLD
    min_coverage_threshold: float = MIN_COVERAGE_THRESHOLD
    max_mae_threshold: float = MAX_MAE_THRESHOLD
    segment_metrics: Sequence[dict[str, Any]] = field(default_factory=tuple)
    calibration_summary: dict[str, Any] = field(default_factory=dict)
    observed_at: str | None = None
    discovery_inventory_query: str = CANONICAL_DISCOVERY_INVENTORY_SQL
    m6_prediction_coverage_ratio: float | None = None
    m12_prediction_coverage_ratio: float | None = None
    m6_normalized_mae: float | None = None
    m12_normalized_mae: float | None = None
    _normalized_mae_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m6_normalized_mae_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m12_normalized_mae_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m6_coverage_ratio_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m12_coverage_ratio_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m6_prediction_coverage_ratio_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _m12_prediction_coverage_ratio_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _matched_mean_y_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _unmatched_mean_y_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _realized_revenue_sum_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _mean_realized_revenue_exact: Fraction | None = field(default=None, repr=False, compare=False)
    _exact_mae_evidence: _ExactMaeEvidence | None = field(default=None, repr=False, compare=False)

    @property
    def _effective_m6_prediction_coverage_ratio(self) -> float | Fraction | None:
        if self._m6_prediction_coverage_ratio_exact is not None:
            return self._m6_prediction_coverage_ratio_exact
        if self.m6_prediction_coverage_ratio is not None:
            return self.m6_prediction_coverage_ratio
        cal_matched = self.calibration_summary.get("m6_matched_prediction_count")
        if (
            self.m6_mature_count > 0
            and not isinstance(cal_matched, bool)
            and isinstance(cal_matched, int)
            and cal_matched >= 0
        ):
            return Fraction(cal_matched, self.m6_mature_count)
        raw = self.calibration_summary.get("m6_prediction_coverage_ratio")
        return float(raw) if _is_finite_float(raw) else None

    @property
    def _effective_m12_prediction_coverage_ratio(self) -> float | Fraction | None:
        if self._m12_prediction_coverage_ratio_exact is not None:
            return self._m12_prediction_coverage_ratio_exact
        if self.m12_prediction_coverage_ratio is not None:
            return self.m12_prediction_coverage_ratio
        cal_matched = self.calibration_summary.get("m12_matched_prediction_count")
        if (
            self.m12_mature_count > 0
            and not isinstance(cal_matched, bool)
            and isinstance(cal_matched, int)
            and cal_matched >= 0
        ):
            return Fraction(cal_matched, self.m12_mature_count)
        raw = self.calibration_summary.get("m12_prediction_coverage_ratio")
        return float(raw) if _is_finite_float(raw) else None

    @property
    def _effective_normalized_mae(self) -> float | Fraction:
        return self._normalized_mae_exact if self._normalized_mae_exact is not None else self.normalized_mae

    @property
    def _effective_m6_normalized_mae(self) -> float | Fraction | None:
        if self._m6_normalized_mae_exact is not None:
            return self._m6_normalized_mae_exact
        if self.m6_normalized_mae is not None:
            return self.m6_normalized_mae
        raw = self.calibration_summary.get("m6_normalized_mae")
        return float(raw) if _is_finite_float(raw) else None

    @property
    def _effective_m12_normalized_mae(self) -> float | Fraction | None:
        if self._m12_normalized_mae_exact is not None:
            return self._m12_normalized_mae_exact
        if self.m12_normalized_mae is not None:
            return self.m12_normalized_mae
        raw = self.calibration_summary.get("m12_normalized_mae")
        return float(raw) if _is_finite_float(raw) else None

    def _gate2_evaluation(self) -> _Gate2ThresholdEvaluation:
        return _evaluate_gate2_thresholds(
            provenance=self.provenance,
            lineage_governed=self.is_lineage_governed,
            mature_label_count=self.mature_label_count,
            m6_mature_count=self.m6_mature_count,
            m12_mature_count=self.m12_mature_count,
            prediction_coverage_ratio=self.prediction_coverage_ratio,
            m6_prediction_coverage_ratio=self._effective_m6_prediction_coverage_ratio,
            m12_prediction_coverage_ratio=self._effective_m12_prediction_coverage_ratio,
            m6_coverage_ratio=self._m6_coverage_ratio_exact if self._m6_coverage_ratio_exact is not None else self.m6_coverage_ratio,
            m12_coverage_ratio=self._m12_coverage_ratio_exact if self._m12_coverage_ratio_exact is not None else self.m12_coverage_ratio,
            interval_bounds_coverage_ratio=self.interval_bounds_coverage_ratio,
            p80_coverage=self.p80_coverage,
            normalized_mae=self._effective_normalized_mae,
            m6_normalized_mae=self._effective_m6_normalized_mae,
            m12_normalized_mae=self._effective_m12_normalized_mae,
            activation_threshold=self.activation_threshold,
            min_coverage_threshold=self.min_coverage_threshold,
            max_mae_threshold=self.max_mae_threshold,
        )

    @property
    def is_lineage_governed(self) -> bool:
        if not self.prediction_source_verified:
            return False
        if not self.dataset_snapshot_id or not self.model_version or not self.artifact_lineage_id:
            return False
        if not self.prediction_receipt_hash or not _is_valid_sha256_hex(self.prediction_receipt_hash):
            return False
        if self.model_version != CANONICAL_INVENTORY_VERSION:
            return False
        if self.provenance not in ("authenticated_governed_records", "pg16_query", "pg16_prediction_query", "authenticated_prediction_registry"):
            return False
        return True

    @property
    def is_labels_sufficient(self) -> bool:
        return self._gate2_evaluation().labels_sufficient

    @property
    def is_prediction_coverage_passed(self) -> bool:
        return self._gate2_evaluation().pred_cov_passed

    @property
    def is_coverage_passed(self) -> bool:
        return self._gate2_evaluation().coverage_passed

    @property
    def is_interval_bounds_passed(self) -> bool:
        return self._gate2_evaluation().bounds_cov_passed

    @property
    def is_mae_passed(self) -> bool:
        return self._gate2_evaluation().mae_passed

    @property
    def is_gate2_passed(self) -> bool:
        return self._gate2_evaluation().gate2_passed

    @property
    def status(self) -> str:
        return "ACTIVE" if self.is_gate2_passed else "GOVERNED_DISABLED"

    @property
    def reason_code(self) -> str:
        return self._gate2_evaluation().reason_code

    def _serialized_metrics(self) -> dict[str, float]:
        """Return 4-decimal serialized coverage and MAE metrics shared across artifacts."""
        eff_mae = self._effective_normalized_mae
        return {
            "m6_coverage_ratio": round(float(self.m6_coverage_ratio), 4),
            "m12_coverage_ratio": round(float(self.m12_coverage_ratio), 4),
            "prediction_coverage_ratio": round(float(self.prediction_coverage_ratio), 4),
            "interval_bounds_coverage_ratio": round(float(self.interval_bounds_coverage_ratio), 4),
            "normalized_mae": _round_exact_decimal(eff_mae, 4) if _is_finite_float(eff_mae) else 999.0,
            "p80_coverage": round(float(self.p80_coverage), 4),
        }

    def _serialized_monetary_aggregates(self) -> dict[str, float]:
        """Return 2-decimal exact monetary aggregates shared across summary, handback, and verifier."""
        matched_mean = self._matched_mean_y_exact if self._matched_mean_y_exact is not None else self.matched_mean_y
        unmatched_mean = self._unmatched_mean_y_exact if self._unmatched_mean_y_exact is not None else self.unmatched_mean_y
        rev_sum = self._realized_revenue_sum_exact if self._realized_revenue_sum_exact is not None else self.realized_revenue_sum
        mean_rev = self._mean_realized_revenue_exact if self._mean_realized_revenue_exact is not None else self.mean_realized_revenue
        return {
            "matched_mean_y": _round_exact_decimal(matched_mean, 2),
            "unmatched_mean_y": _round_exact_decimal(unmatched_mean, 2),
            "realized_revenue_sum": _round_exact_decimal(rev_sum, 2),
            "mean_realized_revenue": _round_exact_decimal(mean_rev, 2),
        }

    @property
    def handback_payload(self) -> dict[str, Any]:
        missing_labels = max(0, self.activation_threshold - self.mature_label_count)
        metrics = self._serialized_metrics()
        monetary = self._serialized_monetary_aggregates()
        reasons = []

        if self.is_gate2_passed:
            handback_action = "SiteScore opening outcome M6/M12 coverage calibration benchmark passed Gate 2."
        elif self.provenance == "unreachable_db":
            err_msg = f": {self.db_error}" if self.db_error else ""
            reasons.append(f"PostgreSQL model-ready inventory database query failed{err_msg}")
            handback_action = "Restore PostgreSQL database connection and provide authoritative outcome backfill (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) receipts."
        elif self.provenance == "no_source":
            reasons.append("No database connection or candidate site records were provided")
            handback_action = "Provide authoritative outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) with true M6/M12 realized net revenue, interval bounds, and lineage."
        elif self.provenance == "provided_records":
            reasons.append("Provided records are unauthenticated / non-governed activation input")
            handback_action = "Provide authenticated governed PostgreSQL inventory records with outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001)."
        elif not self.is_lineage_governed:
            reasons.append(
                f"Missing governed dataset snapshot or model/artifact lineage (snapshot={self.dataset_snapshot_id}, model_version={self.model_version}, artifact_lineage_id={self.artifact_lineage_id}; requires authoritative prediction-source resolver ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001)"
            )
            if not self._gate2_evaluation().mae_90d_passed:
                reasons.append(
                    f"Normalized MAE ({self.normalized_mae:.3f}) exceeds maximum threshold ({self.max_mae_threshold:.3f})"
                )
            handback_action = "Provide complete governed dataset snapshot ID/hash and model/artifact lineage resolved via outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001)."
        else:
            reasons.extend(self._gate2_evaluation().threshold_reasons)
            handback_action = (
                f"Provide >= {self.activation_threshold} mature opening outcome labels with complete "
                f"M6 (180d) and M12 (365d) post-opening transaction history, actual p10/p90 interval bounds, and model predictions "
                f"via outcome backfill (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) receipts."
            )

        executable_query = self.discovery_inventory_query
        return {
            "handback_required": not self.is_gate2_passed,
            "reason_code": self.reason_code,
            "governed_disabled": not self.is_gate2_passed,
            "provenance": self.provenance,
            "observed_count": self.observed_count,
            "eligible_count": self.eligible_count,
            "mature_label_count": self.mature_label_count,
            "matched_prediction_count": self.matched_prediction_count,
            "m6_mature_count": self.m6_mature_count,
            "m12_mature_count": self.m12_mature_count,
            "interval_bounds_count": self.interval_bounds_count,
            "in_p80_count": self.in_p80_count,
            "matched_mean_y": monetary["matched_mean_y"],
            "unmatched_mean_y": monetary["unmatched_mean_y"],
            "realized_revenue_sum": monetary["realized_revenue_sum"],
            "mean_realized_revenue": monetary["mean_realized_revenue"],
            "mature_population_digest": self.mature_population_digest,
            "population_aggregate_digest": self.population_aggregate_digest,
            "activation_threshold": self.activation_threshold,
            "missing_labels_delta": missing_labels,
            "m6_coverage_ratio": metrics["m6_coverage_ratio"],
            "m12_coverage_ratio": metrics["m12_coverage_ratio"],
            "prediction_coverage_ratio": metrics["prediction_coverage_ratio"],
            "interval_bounds_coverage_ratio": metrics["interval_bounds_coverage_ratio"],
            "normalized_mae": metrics["normalized_mae"],
            "p80_coverage": metrics["p80_coverage"],
            "reasons": reasons,
            "handback_action": handback_action,
            "outcome_backfill_contract": {
                "owner": "Human/Ops",
                "task_id": "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001",
                "scope": "Provide authoritative M6 (180d) and M12 (365d) post-opening net revenue labels for historical opened candidate sites.",
                "discovery_source_identity": "model_ready.candidate_site_view",
                "discovery_query_id": "sitescore_opening_outcome_discovery_query_v1",
                "required_source_identity": "authoritative_opening_outcome_m6_m12_store_ledger",
                "required_query_id": "sitescore_authoritative_m6_m12_outcome_query_v1",
                "required_evidence_owner": "Human/Ops",
                "source_identity": "UNVERIFIED",
                "query_id": "UNVERIFIED",
                "dataset_snapshot_hash": "UNVERIFIED",
                "lineage_id": "UNVERIFIED",
                "freshness_timestamp": "UNVERIFIED",
                "evidence_owner": "UNVERIFIED",
                "eligibility_definition": "is_training_eligible IS True or eligible IS True",
                "maturity_definition": MATURITY_90D_DEFINITION,
                "m6_maturity_definition": "store_age_days >= 180 AND realized_180d_net_revenue IS NOT NULL AND realized_180d_net_revenue >= 0",
                "m12_maturity_definition": "store_age_days >= 365 AND realized_365d_net_revenue IS NOT NULL AND realized_365d_net_revenue >= 0",
                "observed_count": self.observed_count,
                "eligible_count": self.eligible_count,
                "mature_count": self.mature_label_count,
                "m6_mature_count": self.m6_mature_count,
                "m12_mature_count": self.m12_mature_count,
                "matched_prediction_count": self.matched_prediction_count,
                "interval_bounds_count": self.interval_bounds_count,
                "in_p80_count": self.in_p80_count,
                "mature_population_digest": self.mature_population_digest,
                "population_aggregate_digest": self.population_aggregate_digest,
                "required_fields": [
                    "authoritative_source_identity",
                    "query_id",
                    "dataset_snapshot_hash",
                    "artifact_lineage_id",
                    "evidence_owner",
                    "source_freshness_timestamp",
                    "maturity_definition",
                    "opened_on",
                    "store_age_days",
                    "90d_days",
                    "label_covered_days",
                    "label_maturity_time",
                    "realized_90d_net_revenue",
                    "m6_maturity_definition",
                    "m12_maturity_definition",
                    "realized_180d_net_revenue",
                    "realized_365d_net_revenue",
                    "observed_count",
                    "eligible_count",
                    "m6_mature_count",
                    "m12_mature_count",
                    "matched_prediction_count",
                    "interval_bounds_count",
                    "in_p80_count",
                    "mature_population_digest",
                    "population_aggregate_digest",
                ],
                "discovery_inventory_query": executable_query,
                "note": "Store age (store_age_days) and 90-day discovery inventory are preconditions/discovery only; they are not M6/M12 outcome evidence. ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001 must supply realized_180d_net_revenue and realized_365d_net_revenue.",
                "receipt_required": True,
            },
            "prediction_source_contract": {
                "owner": "SiteScore Platform Team",
                "task_id": "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001",
                "scope": "Provide authoritative prediction-source resolver joining model predictions, p10/p90 interval bounds, and governed dataset snapshot / model / artifact lineage.",
                "required_fields": [
                    "predicted_revenue",
                    "p10",
                    "p90",
                    "dataset_snapshot_id",
                    "model_version",
                    "artifact_lineage_id",
                ],
                "receipt_required": True,
            },
            "backfill_owner": "Human/Ops",
            "backfill_task_id": "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001",
            "prediction_source_task_id": "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001",
            "discovery_inventory_query": executable_query,
            "backfill_receipt_required": True,
        }

    def to_dict(self) -> dict[str, Any]:
        metrics = self._serialized_metrics()
        monetary = self._serialized_monetary_aggregates()
        is_governed_active = self.is_gate2_passed and self.is_lineage_governed
        res = {
            "provenance": self.provenance,
            "dataset_snapshot_id": self.dataset_snapshot_id if is_governed_active else None,
            "model_version": self.model_version if is_governed_active else None,
            "artifact_lineage_id": self.artifact_lineage_id if is_governed_active else None,
            "observed_count": self.observed_count,
            "eligible_count": self.eligible_count,
            "mature_label_count": self.mature_label_count,
            "m6_mature_count": self.m6_mature_count,
            "m12_mature_count": self.m12_mature_count,
            "matched_prediction_count": self.matched_prediction_count,
            "interval_bounds_count": self.interval_bounds_count,
            "in_p80_count": self.in_p80_count,
            "matched_mean_y": monetary["matched_mean_y"],
            "unmatched_mean_y": monetary["unmatched_mean_y"],
            "realized_revenue_sum": monetary["realized_revenue_sum"],
            "mean_realized_revenue": monetary["mean_realized_revenue"],
            "mature_population_digest": self.mature_population_digest,
            "population_aggregate_digest": self.population_aggregate_digest,
            "prediction_coverage_ratio": metrics["prediction_coverage_ratio"],
            "interval_bounds_coverage_ratio": metrics["interval_bounds_coverage_ratio"],
            "m6_coverage_ratio": metrics["m6_coverage_ratio"],
            "m12_coverage_ratio": metrics["m12_coverage_ratio"],
            "normalized_mae": metrics["normalized_mae"],
            "p80_coverage": metrics["p80_coverage"],
            "activation_threshold": self.activation_threshold,
            "min_coverage_threshold": self.min_coverage_threshold,
            "max_mae_threshold": self.max_mae_threshold,
            "prediction_source_verified": self.prediction_source_verified,
            "prediction_receipt_hash": self.prediction_receipt_hash if (self.prediction_receipt_hash and self.prediction_source_verified) else "UNVERIFIED",
            "is_gate2_passed": self.is_gate2_passed,
            "status": self.status,
            "reason_code": self.reason_code,
            "handback_payload": self.handback_payload,
            "calibration_summary": self.calibration_summary,
            "segment_metrics": list(self.segment_metrics),
            "observed_at": self.observed_at,
        }
        if self._exact_mae_evidence is not None and (
            self.mature_label_count > 0 or self.m6_mature_count > 0 or self.m12_mature_count > 0
        ):
            res["exact_mae_evidence"] = self._exact_mae_evidence.to_payload()
        if self.db_error:
            res["db_error"] = self.db_error
        return res


def evaluate_sitescore_opening_outcome_benchmark(
    records: Sequence[dict[str, Any]] | None = None,
    *,
    prediction_receipt: dict[str, Any] | None = None,
    model_registry_evidence: Any | None = None,
    provenance: str = "provided_records",
    db_error: str | None = None,
    dataset_snapshot_id: str | None = None,
    model_version: str | None = None,
    artifact_lineage_id: str | None = None,
    activation_threshold: int = ACTIVATION_THRESHOLD,
    min_coverage: float = MIN_COVERAGE_THRESHOLD,
    max_mae: float = MAX_MAE_THRESHOLD,
    observed_at: str | datetime | None = None,
    discovery_inventory_query: str = CANONICAL_DISCOVERY_INVENTORY_SQL,
) -> SiteScoreOpeningOutcomeBenchmarkResult:
    """Evaluate candidate store records against M6/M12 inventory coverage & calibration thresholds."""
    records, prediction_receipt = _read_source_rows(records or [], prediction_receipt)

    if db_error is not None:
        provenance = "unreachable_db"

    prediction_source_verified = False
    prediction_receipt_hash: str | None = None
    if records and provenance in ("authenticated_governed_records", "pg16_query", "pg16_prediction_query", "authenticated_prediction_registry"):
        from models.sitescore.prediction_source import verify_sitescore_prediction_source
        verif_res = verify_sitescore_prediction_source(
            records,
            prediction_receipt=prediction_receipt,
            model_registry_evidence=model_registry_evidence,
            expected_snapshot_id=dataset_snapshot_id,
            expected_model_version=model_version,
            expected_lineage_id=artifact_lineage_id,
            provenance=provenance,
        )
        if verif_res.is_valid:
            prediction_source_verified = True
            prediction_receipt_hash = verif_res.prediction_receipt_hash
            if not dataset_snapshot_id:
                dataset_snapshot_id = verif_res.dataset_snapshot_id
            if not model_version:
                model_version = verif_res.model_version
            if not artifact_lineage_id:
                artifact_lineage_id = verif_res.artifact_lineage_id

            auth_records = None
            if prediction_receipt and isinstance(prediction_receipt.get("records"), list):
                auth_records = prediction_receipt["records"]
            elif model_registry_evidence:
                auth_records = (
                    getattr(model_registry_evidence, "prediction_records", None)
                    or (model_registry_evidence.get("prediction_records") if isinstance(model_registry_evidence, dict) else None)
                    or getattr(model_registry_evidence, "records", None)
                    or (model_registry_evidence.get("records") if isinstance(model_registry_evidence, dict) else None)
                )

            if auth_records and isinstance(auth_records, list):
                rec_lookup = {}
                for rec_item in auth_records:
                    if isinstance(rec_item, dict):
                        eid = str(rec_item.get("entity_id") or rec_item.get("store_id") or "")
                        as_of = str(rec_item.get("prediction_as_of") or rec_item.get("opened_on") or "")
                        ver = str(rec_item.get("model_version") or model_version or "")
                        hor = str(rec_item.get("horizon_code") or "90d")
                        rec_lookup[(eid, as_of, ver, hor)] = rec_item
                        sid = str(rec_item.get("store_id") or "")
                        if sid and sid != eid:
                            rec_lookup[(sid, as_of, ver, hor)] = rec_item

                bound_records = []
                for r in records:
                    r_copy = dict(r)
                    eid = str(r_copy.get("entity_id") or r_copy.get("store_id") or "")
                    sid = str(r_copy.get("store_id") or eid)
                    as_of = str(r_copy.get("prediction_as_of") or r_copy.get("opened_on") or "")
                    ver = str(r_copy.get("model_version") or model_version or "")
                    hor = str(r_copy.get("horizon_code") or "90d")
                    matched_rec = rec_lookup.get((eid, as_of, ver, hor)) or rec_lookup.get((sid, as_of, ver, hor))
                    if matched_rec is not None:
                        matched_opened = matched_rec.get("opened_on")
                        matched_opened_str = str(matched_opened).strip() if matched_opened is not None else ""
                        if matched_opened_str and _is_missing_opened_on(r_copy.get("opened_on")):
                            matched_as_of_str = str(matched_rec.get("prediction_as_of") or "").strip()
                            caller_as_of_str = str(r_copy.get("prediction_as_of") or "").strip()
                            if (
                                (not matched_as_of_str or matched_as_of_str == matched_opened_str)
                                and (not caller_as_of_str or caller_as_of_str == matched_opened_str)
                            ):
                                r_copy["opened_on"] = matched_opened
                        r_copy["predicted_revenue"] = matched_rec.get("predicted_revenue")
                        r_copy["predicted_m6_revenue"] = matched_rec.get("predicted_m6_revenue")
                        r_copy["predicted_m12_revenue"] = matched_rec.get("predicted_m12_revenue")
                        r_copy["horizon_code"] = str(matched_rec.get("horizon_code") or hor)
                        r_copy["p10"] = matched_rec.get("p10")
                        r_copy["p90"] = matched_rec.get("p90")
                        r_copy["p50"] = matched_rec.get("p50")
                    else:
                        r_copy["predicted_revenue"] = None
                        r_copy["predicted_m6_revenue"] = None
                        r_copy["predicted_m12_revenue"] = None
                        r_copy["p10"] = None
                        r_copy["p90"] = None
                        r_copy["p50"] = None
                    bound_records.append(normalize_candidate_site_inventory_row(r_copy))
                records = bound_records

    records = _fold_predictions_by_source_row(records)
    if prediction_source_verified:
        # B1 check: 90d predictions that all equal the 90d label are a y_pred=y_true substitution.
        # Checked per store, so predictions for longer horizons cannot hide it.
        outcomes_with_pred = [
            r for r in records if r["predicted_revenue"] is not None and r["realized_90d_net_revenue"] is not None
        ]
        if len(outcomes_with_pred) >= 5 and all(
            float(r["predicted_revenue"]) == float(r["realized_90d_net_revenue"]) for r in outcomes_with_pred
        ):
            prediction_source_verified = False
    observed_count = len(records)

    eligible_count = sum(1 for r in records if _is_strictly_eligible(r))

    ref_date: date | None
    ref_dt: datetime | None
    observed_at_iso: str | None = None
    if isinstance(observed_at, str):
        observed_at_iso = observed_at
        ref_date = _to_utc_date(observed_at)
        ref_dt = _to_utc_datetime(observed_at)
    elif isinstance(observed_at, _DATETIME_TYPE):
        observed_at_iso = observed_at.isoformat().replace("+00:00", "Z")
        ref_date = _to_utc_date(observed_at)
        ref_dt = _to_utc_datetime(observed_at)
    elif observed_at is None:
        now = datetime.now(UTC)
        ref_date = now.date()
        ref_dt = now
        observed_at_iso = now.isoformat().replace("+00:00", "Z")
    else:
        # An explicitly invalid as_of must not silently become today's date.
        ref_date = None
        ref_dt = None

    def get_days_elapsed(r: dict[str, Any], key: str) -> int | None:
        # A reported window can limit observation time but cannot extend store age.
        if ref_date is None:
            return None
        bounds: list[int] = []
        for field_name in (key, "store_age_days"):
            value = r.get(field_name)
            if value is not None:
                if not isinstance(value, (int, float)) or not _is_finite_float(value):
                    return None
                bounds.append(int(value))
        opened = r.get("opened_on")
        if not _is_missing_opened_on(opened):
            opened_date = _to_calendar_date(opened)
            if opened_date is None:
                return None
            bounds.append((ref_date - opened_date).days)
        return min(bounds, default=None)

    def _is_label_maturity_satisfied(r: dict[str, Any], store_age_days: int | float) -> bool:
        if "label_maturity_time" not in r:
            return True
        maturity_dt = _to_utc_datetime(r["label_maturity_time"])
        if maturity_dt is None or ref_date is None or ref_dt is None:
            return False
        # The verified store age fixes the opening day whether it came from opened_on, store_age_days or
        # both, so a label claiming to mature before day 90 contradicts it either way.
        opened_dt = datetime(ref_date.year, ref_date.month, ref_date.day, tzinfo=UTC) - timedelta(days=store_age_days)
        return opened_dt + timedelta(days=90) <= maturity_dt <= ref_dt

    def _has_valid_90d_maturity(r: dict[str, Any]) -> bool:
        if ref_date is None or ref_dt is None:
            return False

        ages: set[int | float] = set()
        opened = r.get("opened_on")
        if not _is_missing_opened_on(opened):
            opened_date = _to_calendar_date(opened)
            if opened_date is None:
                return False
            ages.add((ref_date - opened_date).days)

        store_age = r.get("store_age_days")
        if store_age is not None:
            if not isinstance(store_age, (int, float)) or not _is_finite_float(store_age):
                return False
            ages.add(store_age)

        # The handback query defines store_age_days as CURRENT_DATE - opened_on, the same quantity taken on
        # the extraction date. A larger value contradicts opened_on. A smaller one could be an earlier
        # extraction, but no column records that date, so it cannot be reconciled and is refused as well.
        if len(ages) != 1:
            return False
        observable_days = ages.pop()
        if observable_days < 90:
            return False
        if not _is_label_maturity_satisfied(r, observable_days):
            return False

        if r.get("90d_covered") not in (None, True):
            return False
        if r.get("exclusion_reason") == "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE":
            return False
        if "data_quality_score" in r and r["data_quality_score"] is not None:
            dqs = r["data_quality_score"]
            if not isinstance(dqs, (int, float)) or not _is_finite_float(dqs):
                return False
            if float(dqs) != 1.0:
                return False

        # Validate every provided window before any of them may prove coverage.
        provided: set[str] = set()
        for field_name in (*_OBSERVED_WINDOW_FIELDS, _NOMINAL_WINDOW_FIELD):
            value = r.get(field_name)
            if value is None:
                continue
            if not isinstance(value, (int, float)) or not _is_finite_float(value):
                return False
            if not 90 <= value <= observable_days:
                return False
            provided.add(field_name)

        if provided & {"90d_days", "label_covered_days"}:
            return True
        # The view's nominal horizon needs its completeness score (checked above).
        if _NOMINAL_WINDOW_FIELD in provided and r.get("data_quality_score") is not None:
            return True
        # A longer window covers the first 90 days only when it observed every day the store lived in it
        # (its full horizon, or the whole store age if younger) and is not marked incomplete; a partial
        # count could be missing days inside the first 90.
        if any(r.get(flag) not in (None, True) for flag in ("m6_covered", "m12_covered")):
            return False
        return any(
            field_name in provided and r[field_name] >= min(horizon, observable_days)
            for field_name, horizon in (("m6_days", 180), ("m12_days", 365))
        )

    # Build eligible outcome records first so M6/M12 legacy rules remain intact
    # while the sole 90d mature cohort enforces observation window, age, and cutoff.
    eligible_outcome_records = [
        r for r in records
        if _is_strictly_eligible(r)
        and _is_valid_realized_outcome(r.get("realized_90d_net_revenue"))
    ]
    mature_records = [r for r in eligible_outcome_records if _has_valid_90d_maturity(r)]
    mature_label_count = len(mature_records)

    def has_explicit_m6_outcome(r: dict[str, Any]) -> bool:
        # Must have explicit realized M6 outcome data AND store age >= 180 days
        if not _is_valid_realized_outcome(r["realized_m6_net_revenue"]):
            return False

        if r.get("m6_covered") not in (None, True):
            return False

        days = get_days_elapsed(r, "m6_days")
        if days is None or days < 180:
            return False
        return True

    def has_explicit_m12_outcome(r: dict[str, Any]) -> bool:
        # Must have explicit realized M12 outcome data AND store age >= 365 days
        if not _is_valid_realized_outcome(r["realized_m12_net_revenue"]):
            return False

        if r.get("m12_covered") not in (None, True):
            return False

        days = get_days_elapsed(r, "m12_days")
        if days is None or days < 365:
            return False
        return True

    m6_mature_records = [r for r in eligible_outcome_records if has_explicit_m6_outcome(r)]
    m6_mature = len(m6_mature_records)
    m6_pairs: list[tuple[Any, Any]] = []
    for r in m6_mature_records:
        if _is_valid_prediction_value(r["predicted_m6_revenue"]):
            m6_pairs.append((r["realized_m6_net_revenue"], r["predicted_m6_revenue"]))

    m6_matched_count = len(m6_pairs)
    m6_prediction_coverage_ratio_exact = (
        Fraction(m6_matched_count, m6_mature) if m6_mature > 0 else Fraction(0)
    )
    m6_prediction_coverage_ratio = float(m6_prediction_coverage_ratio_exact)
    m6_metrics = _compute_exact_mae_metrics(m6_pairs)
    m6_normalized_mae = m6_metrics.normalized_mae
    m6_normalized_mae_exact = m6_metrics.normalized_mae_exact

    m12_mature_records = [r for r in eligible_outcome_records if has_explicit_m12_outcome(r)]
    m12_mature = len(m12_mature_records)
    m12_pairs: list[tuple[Any, Any]] = []
    for r in m12_mature_records:
        if _is_valid_prediction_value(r["predicted_m12_revenue"]):
            m12_pairs.append((r["realized_m12_net_revenue"], r["predicted_m12_revenue"]))

    m12_matched_count = len(m12_pairs)
    m12_prediction_coverage_ratio_exact = (
        Fraction(m12_matched_count, m12_mature) if m12_mature > 0 else Fraction(0)
    )
    m12_prediction_coverage_ratio = float(m12_prediction_coverage_ratio_exact)
    m12_metrics = _compute_exact_mae_metrics(m12_pairs)
    m12_normalized_mae = m12_metrics.normalized_mae
    m12_normalized_mae_exact = m12_metrics.normalized_mae_exact

    m6_mature_in_90d = sum(1 for r in mature_records if has_explicit_m6_outcome(r))
    m12_mature_in_90d = sum(1 for r in mature_records if has_explicit_m12_outcome(r))
    m6_coverage_ratio_exact = (
        Fraction(m6_mature_in_90d, mature_label_count) if mature_label_count > 0 else Fraction(0)
    )
    m12_coverage_ratio_exact = (
        Fraction(m12_mature_in_90d, mature_label_count) if mature_label_count > 0 else Fraction(0)
    )
    m6_coverage_ratio = float(m6_coverage_ratio_exact)
    m12_coverage_ratio = float(m12_coverage_ratio_exact)

    # B2 fix: Matched population contains records that have BOTH valid finite outcome AND valid finite prediction
    matched_records = [
        r for r in mature_records if _is_finite_float(r.get("predicted_revenue"))
    ]
    matched_prediction_count = len(matched_records)
    prediction_coverage_ratio = (matched_prediction_count / mature_label_count) if mature_label_count > 0 else 0.0

    matched_90d_pairs: list[tuple[Any, Any]] = []
    in_p80_count = 0
    interval_bounds_count = 0

    for r in mature_records:
        pred_val = r.get("predicted_revenue")
        if not _is_finite_float(pred_val):
            continue

        y_true_raw = r.get("realized_90d_net_revenue", 0)
        y_true = float(y_true_raw)
        matched_90d_pairs.append((y_true_raw, pred_val))

        p10_raw = r.get("p10")
        p90_raw = r.get("p90")
        # B1 fix: Verify both interval bounds are finite floats
        if _is_finite_float(p10_raw) and _is_finite_float(p90_raw):
            p10 = float(p10_raw)
            p90 = float(p90_raw)
            if p10 <= p90:
                interval_bounds_count += 1
                if p10 <= y_true <= p90:
                    in_p80_count += 1

    # B2 fix: Compute mean_y and MAE over the exact same matched population!
    matched_90d_metrics = _compute_exact_mae_metrics(matched_90d_pairs)
    matched_mean_y_exact = matched_90d_metrics.mean_y_exact
    matched_mean_y = matched_90d_metrics.mean_y
    normalized_mae = matched_90d_metrics.normalized_mae
    normalized_mae_exact = matched_90d_metrics.normalized_mae_exact

    # B1 fix: Compute mean_y for unmatched mature population and reconcile overall realized_revenue_sum
    unmatched_records = [r for r in mature_records if not _is_finite_float(r.get("predicted_revenue"))]
    unmatched_count = len(unmatched_records)
    if unmatched_count > 0:
        unmatched_sum_exact = _sum_exact_decimal_values(
            [r.get("realized_90d_net_revenue", 0) for r in unmatched_records]
        )
        unmatched_mean_y_exact = unmatched_sum_exact / unmatched_count
    else:
        unmatched_mean_y_exact = Fraction(0)
    unmatched_mean_y = float(unmatched_mean_y_exact)

    realized_revenue_sum_exact = _sum_exact_decimal_values(
        [r.get("realized_90d_net_revenue", 0) for r in mature_records]
    )
    realized_revenue_sum = float(realized_revenue_sum_exact)
    overall_mean_y_exact = (
        (realized_revenue_sum_exact / mature_label_count) if mature_label_count > 0 else Fraction(0)
    )
    overall_mean_y = float(overall_mean_y_exact)

    p80_coverage = (in_p80_count / mature_label_count) if mature_label_count > 0 else 0.0
    interval_bounds_coverage_ratio = (interval_bounds_count / mature_label_count) if mature_label_count > 0 else 0.0

    segments: dict[str, list[dict[str, Any]]] = {}
    for r in mature_records:
        fmt = str(r["target_format_code"] or "UNKNOWN")
        segments.setdefault(fmt, []).append(r)

    segment_metrics = []
    segment_mae_metrics: dict[str, _ExactMaeMetrics] = {}
    for fmt, seg_records in sorted(segments.items()):
        seg_count = len(seg_records)
        seg_pred_records = [r for r in seg_records if _is_finite_float(r.get("predicted_revenue"))]
        seg_mae_metrics = _compute_exact_mae_metrics(
            [(r.get("realized_90d_net_revenue", 0), r["predicted_revenue"]) for r in seg_pred_records]
        )
        segment_mae_metrics[fmt] = seg_mae_metrics
        seg_mae = _round_exact_decimal(seg_mae_metrics.mae_exact, 2) if seg_mae_metrics.mae_exact is not None else 0.0
        segment_metrics.append({
            "segment_name": "target_format_code",
            "segment_value": fmt,
            "record_count": seg_count,
            "metrics": {
                "mae": seg_mae,
                "m6_coverage": round(sum(1 for r in seg_records if has_explicit_m6_outcome(r)) / seg_count, 4),
                "m12_coverage": round(sum(1 for r in seg_records if has_explicit_m12_outcome(r)) / seg_count, 4),
                "prediction_coverage": round(len(seg_pred_records) / seg_count, 4),
            },
        })

    exact_mae_evidence = _ExactMaeEvidence(
        matched_90d=matched_90d_metrics,
        m6=m6_metrics,
        m12=m12_metrics,
        unmatched_revenue_sum=realized_revenue_sum_exact - matched_90d_metrics.realized_revenue_sum,
        segments=segment_mae_metrics,
    )
    calibration_summary = {
        **exact_mae_evidence.calibration_display(),
        "m6_prediction_coverage_ratio": round(m6_prediction_coverage_ratio, 4),
        "m12_prediction_coverage_ratio": round(m12_prediction_coverage_ratio, 4),
        "matched_mean_realized_revenue": _round_exact_decimal(matched_mean_y_exact, 2),
        "unmatched_mean_realized_revenue": _round_exact_decimal(unmatched_mean_y_exact, 2),
        "prediction_coverage_ratio": round(prediction_coverage_ratio, 4),
        "interval_bounds_coverage_ratio": round(interval_bounds_coverage_ratio, 4),
        "p80_coverage_ratio": round(p80_coverage, 4),
        "mean_realized_revenue": _round_exact_decimal(overall_mean_y_exact, 2),
    }

    # Bind every row behind any mature denominator, so an M6/M12-only population stays tamper-evident.
    bound_population = [
        r for r in eligible_outcome_records
        if _has_valid_90d_maturity(r) or has_explicit_m6_outcome(r) or has_explicit_m12_outcome(r)
    ]
    if bound_population:
        # Sorting by complete content leaves no tie that row order could break.
        canonical_rows = sorted(
            json.dumps(
                _build_canonical_manifest_record(r, get_days_elapsed(r, "m6_days"), get_days_elapsed(r, "m12_days")),
                sort_keys=True,
            )
            for r in bound_population
        )
        raw_payload = json.dumps(canonical_rows)
        mature_population_digest = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        population_aggregate_digest = compute_population_aggregate_digest(
            mature_population_digest,
            mature_label_count,
            matched_prediction_count,
            realized_revenue_sum_exact,
            matched_mean_y_exact,
            unmatched_mean_y_exact,
        )
    else:
        mature_population_digest = "UNAVAILABLE"
        population_aggregate_digest = "UNAVAILABLE"

    return SiteScoreOpeningOutcomeBenchmarkResult(
        observed_count=observed_count,
        eligible_count=eligible_count,
        mature_label_count=mature_label_count,
        matched_prediction_count=matched_prediction_count,
        m6_mature_count=m6_mature,
        m12_mature_count=m12_mature,
        interval_bounds_count=interval_bounds_count,
        in_p80_count=in_p80_count,
        matched_mean_y=matched_mean_y,
        unmatched_mean_y=unmatched_mean_y,
        realized_revenue_sum=realized_revenue_sum,
        mean_realized_revenue=overall_mean_y,
        mature_population_digest=mature_population_digest,
        population_aggregate_digest=population_aggregate_digest,
        m6_coverage_ratio=m6_coverage_ratio,
        m12_coverage_ratio=m12_coverage_ratio,
        normalized_mae=normalized_mae,
        p80_coverage=p80_coverage,
        prediction_coverage_ratio=prediction_coverage_ratio,
        interval_bounds_coverage_ratio=interval_bounds_coverage_ratio,
        dataset_snapshot_id=dataset_snapshot_id,
        model_version=model_version,
        artifact_lineage_id=artifact_lineage_id,
        provenance=provenance,
        db_error=db_error,
        prediction_source_verified=prediction_source_verified,
        prediction_receipt_hash=prediction_receipt_hash,
        activation_threshold=activation_threshold,
        min_coverage_threshold=min_coverage,
        max_mae_threshold=max_mae,
        segment_metrics=tuple(segment_metrics),
        calibration_summary=calibration_summary,
        observed_at=observed_at_iso,
        discovery_inventory_query=discovery_inventory_query,
        m6_prediction_coverage_ratio=m6_prediction_coverage_ratio,
        m12_prediction_coverage_ratio=m12_prediction_coverage_ratio,
        m6_normalized_mae=m6_normalized_mae,
        m12_normalized_mae=m12_normalized_mae,
        _normalized_mae_exact=normalized_mae_exact,
        _m6_normalized_mae_exact=m6_normalized_mae_exact,
        _m12_normalized_mae_exact=m12_normalized_mae_exact,
        _m6_coverage_ratio_exact=m6_coverage_ratio_exact,
        _m12_coverage_ratio_exact=m12_coverage_ratio_exact,
        _m6_prediction_coverage_ratio_exact=m6_prediction_coverage_ratio_exact,
        _m12_prediction_coverage_ratio_exact=m12_prediction_coverage_ratio_exact,
        _matched_mean_y_exact=matched_mean_y_exact,
        _unmatched_mean_y_exact=unmatched_mean_y_exact,
        _realized_revenue_sum_exact=realized_revenue_sum_exact,
        _mean_realized_revenue_exact=overall_mean_y_exact,
        _exact_mae_evidence=exact_mae_evidence,
    )


def build_sitescore_opening_outcome_model_card(
    benchmark: SiteScoreOpeningOutcomeBenchmarkResult,
    *,
    version: str = "candidate-site-view-v2",
    validation_run_id: str | None = None,
    feature_set_id: str | None = None,
    label_set_id: str | None = None,
    training_period: str | None = None,
    validation_period: str | None = None,
    algorithm: str | None = None,
    baseline: str | None = None,
    explainability_method: str | None = None,
    privacy_review: str | None = None,
    security_review: str | None = None,
    approvals: Sequence[ModelCardApproval] | None = None,
    created_at: datetime | str | None = None,
) -> ModelCard:
    """Build a canonical ModelCard carrying SiteScore opening outcome benchmark calibration results."""
    is_governed_active = benchmark.is_gate2_passed and benchmark.is_lineage_governed

    # B2 fix: Reject unverified free caller arguments (approvals, privacy/security reviews, periods, algorithm, baseline, etc.)
    # regardless of is_governed_active status. Sourced facts must come exclusively from verified benchmark attributes or fail closed.
    if not is_governed_active:
        dataset_snapshot_id = "UNAVAILABLE"
        model_version = "UNVERIFIED"
        resolved_val_id = "UNVERIFIED"
    else:
        dataset_snapshot_id = benchmark.dataset_snapshot_id if benchmark.dataset_snapshot_id else "UNAVAILABLE"
        model_version = benchmark.model_version if benchmark.model_version else version
        resolved_val_id = benchmark.artifact_lineage_id if benchmark.artifact_lineage_id else "UNVERIFIED"

    # Governance facts and approvals are ALWAYS forced to UNVERIFIED / UNAVAILABLE / () unless populated by an authoritative receipt
    resolved_feature_set_id = "UNVERIFIED"
    resolved_label_set_id = "UNVERIFIED"
    resolved_training_period = "UNAVAILABLE"
    resolved_validation_period = "UNAVAILABLE"
    resolved_algorithm = "UNAVAILABLE"
    resolved_baseline = "UNAVAILABLE"
    resolved_explainability_method = "UNAVAILABLE"
    resolved_privacy_review = "UNVERIFIED"
    resolved_security_review = "UNVERIFIED"
    resolved_approvals: tuple[ModelCardApproval, ...] = ()

    metrics = benchmark._serialized_metrics()

    if created_at is None:
        if benchmark.observed_at:
            try:
                card_created_at = datetime.fromisoformat(benchmark.observed_at.replace("Z", "+00:00"))
            except Exception:
                card_created_at = datetime.now(UTC)
        else:
            card_created_at = datetime.now(UTC)
    elif isinstance(created_at, str):
        try:
            card_created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except Exception:
            card_created_at = datetime.now(UTC)
    elif isinstance(created_at, datetime):
        card_created_at = created_at
    else:
        card_created_at = datetime.now(UTC)

    return ModelCard(
        model_name="sitescore_propensity",
        model_version=model_version,
        owner="sitescore-platform-team",
        risk_level=ModelRiskLevel.R4,
        intended_use="Human-reviewed candidate site opening revenue & propensity prioritization",
        not_intended_use="Automatic site lease execution, store opening without human approval",
        dataset_snapshot_id=dataset_snapshot_id,
        validation_run_id=resolved_val_id,
        feature_set_id=resolved_feature_set_id,
        label_set_id=resolved_label_set_id,
        training_period=resolved_training_period,
        validation_period=resolved_validation_period,
        algorithm=resolved_algorithm,
        baseline=resolved_baseline,
        metrics_summary={
            "mature_label_count": float(benchmark.mature_label_count),
            "matched_prediction_count": float(benchmark.matched_prediction_count),
            **metrics,
        },
        segment_metrics=benchmark.segment_metrics,
        calibration_summary=benchmark.calibration_summary,
        explainability_method=resolved_explainability_method,
        limitations=[
            "Requires at least 200 mature opening outcome labels with complete M6/M12 post-opening transactions.",
            "Governed-disabled when label count, M6/M12 window coverage, or interval bound coverage thresholds fail.",
        ],
        known_biases=[
            "Historical opening outcomes reflect store format expansion patterns.",
        ],
        privacy_review=resolved_privacy_review,
        security_review=resolved_security_review,
        release_status="DEV" if is_governed_active else "GOVERNED_DISABLED",
        rollback_conditions=[
            "Normalized MAE > 0.25 on 30-day rolling window",
            "M6 or M12 window coverage ratio drops below 70%",
        ],
        approvals=resolved_approvals,
        created_at=card_created_at,
    )


def compute_handback_sha256(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA256 digest of handback payload."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_model_card_sha256(card_dict: dict[str, Any]) -> str:
    """Compute deterministic SHA256 digest of model card dict excluding integrity envelope."""
    canonical = json.dumps(
        {k: v for k, v in card_dict.items() if k != "integrity"},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_gate2_receipt_sha256(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA256 digest of Gate 2 receipt body excluding integrity hash."""
    canonical = json.dumps(
        {k: v for k, v in payload.items() if k != "integrity"},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_sitescore_gate2_receipt(
    benchmark: SiteScoreOpeningOutcomeBenchmarkResult,
    *,
    inventory_version: str = "candidate-site-view-v2",
    observed_at: str | None = None,
    model_card: ModelCard | dict[str, Any] | None = None,
    model_card_hash: str | None = None,
    prediction_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build Gate 2 audit receipt payload with integrity envelope and artifact hash bindings."""
    ts = observed_at or benchmark.observed_at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    handback_hash = compute_handback_sha256(benchmark.handback_payload)
    if model_card_hash is None:
        if model_card is not None:
            mc_dict = model_card.to_dict() if hasattr(model_card, "to_dict") else model_card
            model_card_hash = compute_model_card_sha256(mc_dict)
        else:
            mc = build_sitescore_opening_outcome_model_card(benchmark, version=inventory_version, created_at=ts)
            model_card_hash = compute_model_card_sha256(mc.to_dict())

    pred_receipt_hash = (
        benchmark.prediction_receipt_hash
        if (benchmark.prediction_receipt_hash and benchmark.prediction_source_verified)
        else "UNVERIFIED"
    )

    payload: dict[str, Any] = {
        "schema_version": GATE2_RECEIPT_SCHEMA_VERSION,
        "kind": GATE2_RECEIPT_KIND,
        "inventory_version": inventory_version,
        "observed_at": ts,
        "model_name": "sitescore_propensity",
        "service": "sitescore",
        "provenance": benchmark.provenance,
        "source_contract": f"model_ready.candidate_site_view@{inventory_version}",
        "gate": "GATE_2",
        "gate_status": "PASSED" if benchmark.is_gate2_passed else "REJECTED_GOVERNED_DISABLED",
        "is_governed_disabled": not benchmark.is_gate2_passed,
        "benchmark_summary": benchmark.to_dict(),
        "handback": benchmark.handback_payload,
        "artifact_hashes": {
            "handback_hash": handback_hash,
            "model_card_hash": model_card_hash,
            "prediction_receipt_hash": pred_receipt_hash,
        },
    }
    if prediction_receipt is not None:
        payload["prediction_receipt"] = prediction_receipt
    if benchmark.db_error:
        payload["db_error"] = benchmark.db_error
    payload["integrity"] = {
        "content_sha256": compute_gate2_receipt_sha256(payload),
        "handback_hash": handback_hash,
        "model_card_hash": model_card_hash,
        "prediction_receipt_hash": pred_receipt_hash,
    }
    return payload


@dataclass(frozen=True)
class Gate2ReceiptVerificationResult:
    is_valid: bool
    reason_code: str
    errors: Sequence[str] = field(default_factory=tuple)


_INSUFFICIENT_EVIDENCE_ERROR = (
    "Insufficient evidence to verify MAE thresholds: no dataset_manifest was provided and the receipt has no "
    "exact_mae_evidence; rounded display values cannot decide a threshold"
)


def _rejected_receipt(errors: Sequence[str]) -> Gate2ReceiptVerificationResult:
    if any("Integrity hash mismatch:" in e for e in errors):
        reason = "INTEGRITY_HASH_MISMATCH"
    elif all(e == _INSUFFICIENT_EVIDENCE_ERROR for e in errors):
        reason = "INSUFFICIENT_EXACT_EVIDENCE"
    else:
        reason = "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    return Gate2ReceiptVerificationResult(False, reason, tuple(errors))


def verify_sitescore_gate2_receipt(
    receipt: dict[str, Any],
    *,
    model_card_artifact: dict[str, Any] | ModelCard | None = None,
    dataset_manifest: Sequence[dict[str, Any]] | None = None,
) -> Gate2ReceiptVerificationResult:
    """Fail-closed verifier for Gate 2 receipt content, duplicate drift, and integrity (Fix for B1-B3)."""
    HEX64_PATTERN = r"^[0-9a-f]{64}$"
    errors: list[str] = []

    if not isinstance(receipt, dict):
        return Gate2ReceiptVerificationResult(False, "INVALID_RECEIPT_TYPE", ("Receipt must be a JSON dictionary",))

    # B1 requirement: model_card_artifact is MANDATORY for receipt verification!
    if model_card_artifact is None:
        errors.append("Missing required model_card_artifact for receipt verification; model card artifact must be provided and substantiated")
        mc_dict: dict[str, Any] | None = None
    else:
        mc_dict = model_card_artifact.to_dict() if hasattr(model_card_artifact, "to_dict") else model_card_artifact
        if not isinstance(mc_dict, dict):
            errors.append("model_card_artifact must be a dictionary or ModelCard instance")
    # B1: Derive verifier lineage strictly from authenticated prediction-source evidence.
    # Until ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001 provides an authoritative prediction-source resolver,
    # prediction-source lineage is unverified and lineage_governed must be False.
    # Submitted reason codes, statuses, or arbitrary strings must never establish lineage authority.
    lineage_governed = False

    try:
        # 1. Integrity hash envelope check
        integrity = receipt.get("integrity")
        if not isinstance(integrity, dict) or not integrity.get("content_sha256"):
            errors.append("Missing integrity.content_sha256 envelope")
        else:
            try:
                expected_sha = compute_gate2_receipt_sha256(receipt)
                if integrity["content_sha256"] != expected_sha:
                    errors.append(f"Integrity hash mismatch: declared {integrity['content_sha256']}, recomputed {expected_sha}")
            except Exception as exc:
                errors.append(f"Integrity hash computation failed: {exc}")

        # 2. Schema version and kind validation
        if receipt.get("schema_version") != GATE2_RECEIPT_SCHEMA_VERSION:
            errors.append(f"Invalid schema_version: expected {GATE2_RECEIPT_SCHEMA_VERSION}, got {receipt.get('schema_version')}")
        if receipt.get("kind") != GATE2_RECEIPT_KIND:
            errors.append(f"Invalid receipt kind: expected {GATE2_RECEIPT_KIND}, got {receipt.get('kind')}")

        summary = receipt.get("benchmark_summary")
        handback = receipt.get("handback")

        if not isinstance(summary, dict):
            errors.append("benchmark_summary must be a dictionary")
            return Gate2ReceiptVerificationResult(False, "MALFORMED_RECEIPT_SUMMARY", tuple(errors))
        if not isinstance(handback, dict):
            errors.append("handback must be a dictionary")
            return Gate2ReceiptVerificationResult(False, "MALFORMED_RECEIPT_HANDBACK", tuple(errors))

        handback_in_summary = summary.get("handback_payload")
        if not isinstance(handback_in_summary, dict):
            errors.append("benchmark_summary.handback_payload must be a dictionary")
            return Gate2ReceiptVerificationResult(False, "MALFORMED_RECEIPT_SUMMARY", tuple(errors))

        # Helper type assertions that reject booleans and non-numeric types
        def _check_strict_int(val: Any, name: str) -> int | None:
            parsed = _is_strict_int(val)
            if parsed is None:
                errors.append(f"Field {name} must be an integer (got {type(val).__name__}: {val!r})")
            return parsed

        def _check_strict_float(val: Any, name: str) -> float | None:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                errors.append(f"Field {name} must be a real number (got {type(val).__name__}: {val!r})")
                return None
            f = float(val)
            if not math.isfinite(f):
                errors.append(f"Field {name} must be finite (got {f})")
                return None
            return f

        def _check_strict_bool(val: Any, name: str) -> bool | None:
            parsed = _is_strict_bool(val)
            if parsed is None:
                errors.append(f"Field {name} must be a boolean (got {type(val).__name__}: {val!r})")
            return parsed

        # Closed key set checks for all dictionaries to reject arbitrary or renamed synthetic metric fields (B3)
        REQUIRED_RECEIPT_KEYS = {
            "schema_version", "kind", "inventory_version", "observed_at",
            "model_name", "service", "provenance", "source_contract",
            "gate", "gate_status", "is_governed_disabled", "benchmark_summary",
            "handback", "artifact_hashes", "integrity",
        }
        ALLOWED_RECEIPT_KEYS = REQUIRED_RECEIPT_KEYS | {"db_error", "prediction_receipt"}
        for k in receipt.keys():
            if k not in ALLOWED_RECEIPT_KEYS:
                errors.append(f"Forbidden or unknown field in top-level receipt: {k!r}")
        for k in REQUIRED_RECEIPT_KEYS:
            if k not in receipt:
                errors.append(f"Missing required field in top-level receipt: {k!r}")

        if mc_dict is not None:
            REQUIRED_MODEL_CARD_KEYS = {
                "model_name", "model_version", "owner", "risk_level", "intended_use",
                "not_intended_use", "dataset_snapshot_id", "validation_run_id",
                "feature_set_id", "label_set_id", "training_period", "validation_period",
                "algorithm", "baseline", "metrics_summary", "segment_metrics",
                "calibration_summary", "explainability_method", "limitations",
                "known_biases", "privacy_review", "security_review", "release_status",
                "rollback_conditions", "approvals", "created_at",
            }
            ALLOWED_MODEL_CARD_KEYS = REQUIRED_MODEL_CARD_KEYS
            for k in mc_dict.keys():
                if k not in ALLOWED_MODEL_CARD_KEYS:
                    errors.append(f"Forbidden or unknown field in top-level model_card: {k!r}")
            for k in REQUIRED_MODEL_CARD_KEYS:
                if k not in mc_dict:
                    errors.append(f"Missing required field in top-level model_card: {k!r}")

        REQUIRED_HANDBACK_KEYS = {
            "handback_required", "reason_code", "governed_disabled", "provenance",
            "observed_count", "eligible_count", "mature_label_count",
            "matched_prediction_count", "m6_mature_count", "m12_mature_count",
            "interval_bounds_count", "in_p80_count", "matched_mean_y",
            "realized_revenue_sum", "mean_realized_revenue",
            "mature_population_digest", "population_aggregate_digest",
            "activation_threshold", "missing_labels_delta", "m6_coverage_ratio",
            "m12_coverage_ratio", "prediction_coverage_ratio",
            "interval_bounds_coverage_ratio", "normalized_mae", "p80_coverage",
            "reasons", "handback_action", "outcome_backfill_contract",
            "prediction_source_contract", "backfill_task_id", "prediction_source_task_id",
            "backfill_receipt_required",
        }
        ALLOWED_HANDBACK_KEYS = REQUIRED_HANDBACK_KEYS | {"unmatched_mean_y", "calibration_summary", "segment_metrics", "message", "backfill_owner", "discovery_inventory_query", "prediction_receipt_hash"}
        for k in handback.keys():
            if k not in ALLOWED_HANDBACK_KEYS:
                errors.append(f"Forbidden or unknown field in handback: {k!r}")
        for k in REQUIRED_HANDBACK_KEYS:
            if k not in handback:
                errors.append(f"Missing required field in handback: {k!r}")
        for k in handback_in_summary.keys():
            if k not in ALLOWED_HANDBACK_KEYS:
                errors.append(f"Forbidden or unknown field in benchmark_summary.handback_payload: {k!r}")
        for k in REQUIRED_HANDBACK_KEYS:
            if k not in handback_in_summary:
                errors.append(f"Missing required field in benchmark_summary.handback_payload: {k!r}")

        bc = handback.get("outcome_backfill_contract")
        if isinstance(bc, dict):
            REQUIRED_OUTCOME_BACKFILL_CONTRACT_KEYS = {
                "owner", "task_id", "scope", "discovery_source_identity", "discovery_query_id",
                "required_source_identity", "required_query_id", "required_evidence_owner",
                "source_identity", "query_id", "dataset_snapshot_hash", "lineage_id",
                "freshness_timestamp", "evidence_owner", "eligibility_definition",
                "maturity_definition", "m6_maturity_definition", "m12_maturity_definition",
                "observed_count", "eligible_count", "mature_count", "m6_mature_count",
                "m12_mature_count", "matched_prediction_count", "interval_bounds_count",
                "in_p80_count", "mature_population_digest", "population_aggregate_digest",
                "required_fields", "discovery_inventory_query", "note", "receipt_required",
            }
            ALLOWED_OUTCOME_BACKFILL_CONTRACT_KEYS = REQUIRED_OUTCOME_BACKFILL_CONTRACT_KEYS
            for k in bc.keys():
                if k not in ALLOWED_OUTCOME_BACKFILL_CONTRACT_KEYS:
                    errors.append(f"Forbidden or unknown field in outcome_backfill_contract: {k!r}")
            for k in REQUIRED_OUTCOME_BACKFILL_CONTRACT_KEYS:
                if k not in bc:
                    errors.append(f"Missing required field in outcome_backfill_contract: {k!r}")

        psc = handback.get("prediction_source_contract")
        if isinstance(psc, dict):
            REQUIRED_PREDICTION_SOURCE_CONTRACT_KEYS = {
                "owner", "task_id", "scope", "required_fields", "receipt_required",
            }
            ALLOWED_PREDICTION_SOURCE_CONTRACT_KEYS = REQUIRED_PREDICTION_SOURCE_CONTRACT_KEYS
            for k in psc.keys():
                if k not in ALLOWED_PREDICTION_SOURCE_CONTRACT_KEYS:
                    errors.append(f"Forbidden or unknown field in prediction_source_contract: {k!r}")
            for k in REQUIRED_PREDICTION_SOURCE_CONTRACT_KEYS:
                if k not in psc:
                    errors.append(f"Missing required field in prediction_source_contract: {k!r}")

        # B1 & B3: Closed allow-list check for benchmark_summary
        REQUIRED_BENCHMARK_SUMMARY_KEYS = {
            "provenance", "dataset_snapshot_id", "model_version", "artifact_lineage_id",
            "observed_count", "eligible_count", "mature_label_count", "m6_mature_count",
            "m12_mature_count", "matched_prediction_count", "interval_bounds_count",
            "in_p80_count", "matched_mean_y", "realized_revenue_sum", "mean_realized_revenue",
            "mature_population_digest", "population_aggregate_digest",
            "prediction_coverage_ratio",
            "interval_bounds_coverage_ratio", "m6_coverage_ratio", "m12_coverage_ratio",
            "normalized_mae", "p80_coverage", "activation_threshold",
            "min_coverage_threshold", "max_mae_threshold", "is_gate2_passed",
            "status", "reason_code", "handback_payload", "calibration_summary",
            "segment_metrics", "observed_at",
        }
        ALLOWED_BENCHMARK_SUMMARY_KEYS = REQUIRED_BENCHMARK_SUMMARY_KEYS | {"unmatched_mean_y", "db_error", "prediction_source_verified", "prediction_receipt_hash", "exact_mae_evidence"}
        for k in summary.keys():
            if k not in ALLOWED_BENCHMARK_SUMMARY_KEYS:
                errors.append(f"Forbidden or unknown metric field in benchmark_summary: {k!r}")
        for k in REQUIRED_BENCHMARK_SUMMARY_KEYS:
            if k not in summary:
                errors.append(f"Missing required field in benchmark_summary: {k!r}")

        # Top-level boolean & enum checks
        rec_gov_disabled = _check_strict_bool(receipt.get("is_governed_disabled"), "is_governed_disabled")
        rec_gate_status = receipt.get("gate_status")
        rec_prov = receipt.get("provenance")
        rec_db_err = receipt.get("db_error") or summary.get("db_error")
        if rec_gate_status not in {"PASSED", "REJECTED_GOVERNED_DISABLED"}:
            errors.append(f"Invalid top-level gate_status: {rec_gate_status!r}")

        # B1: Check pinned identity (gate, model_name, service)
        rec_gate = receipt.get("gate")
        if rec_gate != "GATE_2":
            errors.append(f"Forbidden or unauthenticated gate: {rec_gate!r} (expected 'GATE_2')")

        rec_model_name = receipt.get("model_name")
        if rec_model_name != "sitescore_propensity":
            errors.append(f"Forbidden or unauthenticated model_name: {rec_model_name!r} (expected 'sitescore_propensity')")

        rec_service = receipt.get("service")
        if rec_service != "sitescore":
            errors.append(f"Forbidden or unauthenticated service: {rec_service!r} (expected 'sitescore')")

        if mc_dict is not None:
            mc_model_name = mc_dict.get("model_name")
            if mc_model_name != "sitescore_propensity":
                errors.append(f"model_card.model_name ({mc_model_name!r}) drifts from governed model identity ('sitescore_propensity')")

        # B1 & B2: Check pinned inventory_version, source_contract, and timestamp freshness/reconciliation
        rec_inv_ver = receipt.get("inventory_version")
        if rec_inv_ver != CANONICAL_INVENTORY_VERSION:
            errors.append(f"Forbidden or unauthenticated inventory_version: {rec_inv_ver!r} (expected {CANONICAL_INVENTORY_VERSION!r})")

        rec_src_contract = receipt.get("source_contract")
        if rec_src_contract != CANONICAL_SOURCE_CONTRACT:
            errors.append(f"source_contract mismatch: declared {rec_src_contract!r}, expected {CANONICAL_SOURCE_CONTRACT!r}")

        MAX_EVIDENCE_AGE_DAYS = 30
        now_utc = datetime.now(UTC)
        rec_obs_at = receipt.get("observed_at")
        obs_dt: datetime | None = None
        if not isinstance(rec_obs_at, str):
            errors.append(f"Top-level observed_at must be a string (got {type(rec_obs_at).__name__}: {rec_obs_at!r})")
        else:
            try:
                obs_dt = datetime.fromisoformat(rec_obs_at.replace("Z", "+00:00"))
                if obs_dt.tzinfo is None:
                    errors.append(f"observed_at timestamp must be timezone-aware (got {rec_obs_at!r})")
                elif obs_dt > now_utc + timedelta(seconds=300):
                    errors.append(f"observed_at timestamp is in the future: {rec_obs_at!r}")
                elif obs_dt < now_utc - timedelta(days=MAX_EVIDENCE_AGE_DAYS):
                    errors.append(f"observed_at timestamp is older than maximum evidence age ({MAX_EVIDENCE_AGE_DAYS} days): {rec_obs_at!r}")
            except Exception:
                errors.append(f"Invalid observed_at timestamp format: {rec_obs_at!r}")

        # B1: Validate benchmark_summary.observed_at requirement, freshness, and reconciliation
        sum_obs_at = summary.get("observed_at")
        if not isinstance(sum_obs_at, str):
            errors.append(f"benchmark_summary.observed_at must be a string (got {type(sum_obs_at).__name__}: {sum_obs_at!r})")
        else:
            try:
                sum_dt = datetime.fromisoformat(sum_obs_at.replace("Z", "+00:00"))
                if sum_dt.tzinfo is None:
                    errors.append(f"benchmark_summary.observed_at timestamp must be timezone-aware (got {sum_obs_at!r})")
                elif sum_dt > now_utc + timedelta(seconds=300):
                    errors.append(f"benchmark_summary.observed_at timestamp is in the future: {sum_obs_at!r}")
                elif sum_dt < now_utc - timedelta(days=MAX_EVIDENCE_AGE_DAYS):
                    errors.append(f"benchmark_summary.observed_at timestamp is older than maximum evidence age ({MAX_EVIDENCE_AGE_DAYS} days): {sum_obs_at!r}")
            except Exception:
                errors.append(f"Invalid benchmark_summary.observed_at timestamp format: {sum_obs_at!r}")

            if obs_dt is not None:
                if sum_obs_at != rec_obs_at:
                    errors.append(f"benchmark_summary.observed_at ({sum_obs_at!r}) drifts from top-level observed_at ({rec_obs_at!r})")

        if mc_dict is not None:
            mc_created_str = mc_dict.get("created_at")
            mc_dt: datetime | None = None
            if not isinstance(mc_created_str, str):
                errors.append(f"model_card.created_at must be a string (got {type(mc_created_str).__name__}: {mc_created_str!r})")
            else:
                try:
                    mc_dt = datetime.fromisoformat(mc_created_str.replace("Z", "+00:00"))
                    if mc_dt.tzinfo is None:
                        errors.append(f"model_card.created_at timestamp must be timezone-aware (got {mc_created_str!r})")
                    elif mc_dt > now_utc + timedelta(seconds=300):
                        errors.append(f"model_card.created_at timestamp is in the future: {mc_created_str!r}")
                    elif mc_dt < now_utc - timedelta(days=MAX_EVIDENCE_AGE_DAYS):
                        errors.append(f"model_card.created_at timestamp is older than maximum evidence age ({MAX_EVIDENCE_AGE_DAYS} days): {mc_created_str!r}")
                except Exception:
                    errors.append(f"Invalid model_card.created_at timestamp format: {mc_created_str!r}")

            if obs_dt is not None and mc_dt is not None:
                if abs((obs_dt - mc_dt).total_seconds()) > 300:
                    errors.append(f"observed_at ({rec_obs_at}) drifts from model_card.created_at ({mc_created_str})")

        # Validate numeric types in summary
        obs = _check_strict_int(summary.get("observed_count"), "benchmark_summary.observed_count")
        elg = _check_strict_int(summary.get("eligible_count"), "benchmark_summary.eligible_count")
        mat = _check_strict_int(summary.get("mature_label_count"), "benchmark_summary.mature_label_count")
        match_cnt = _check_strict_int(summary.get("matched_prediction_count"), "benchmark_summary.matched_prediction_count")
        m6_mat = _check_strict_int(summary.get("m6_mature_count"), "benchmark_summary.m6_mature_count")
        m12_mat = _check_strict_int(summary.get("m12_mature_count"), "benchmark_summary.m12_mature_count")
        bounds_cnt = _check_strict_int(summary.get("interval_bounds_count"), "benchmark_summary.interval_bounds_count")
        p80_cnt = _check_strict_int(summary.get("in_p80_count"), "benchmark_summary.in_p80_count")

        m6_cov = _check_strict_float(summary.get("m6_coverage_ratio"), "benchmark_summary.m6_coverage_ratio")
        m12_cov = _check_strict_float(summary.get("m12_coverage_ratio"), "benchmark_summary.m12_coverage_ratio")
        pred_cov = _check_strict_float(summary.get("prediction_coverage_ratio"), "benchmark_summary.prediction_coverage_ratio")
        bounds_cov = _check_strict_float(summary.get("interval_bounds_coverage_ratio"), "benchmark_summary.interval_bounds_coverage_ratio")
        p80_cov = _check_strict_float(summary.get("p80_coverage"), "benchmark_summary.p80_coverage")
        norm_mae = _check_strict_float(summary.get("normalized_mae"), "benchmark_summary.normalized_mae")

        # B1: Check population digests & cryptographic binding
        sum_pop_dig = summary.get("mature_population_digest")
        sum_agg_dig = summary.get("population_aggregate_digest")
        hb_pop_dig = handback.get("mature_population_digest")
        hb_agg_dig = handback.get("population_aggregate_digest")

        if hb_pop_dig != sum_pop_dig:
            errors.append(f"handback.mature_population_digest ({hb_pop_dig!r}) drifts from summary.mature_population_digest ({sum_pop_dig!r})")
        if hb_agg_dig != sum_agg_dig:
            errors.append(f"handback.population_aggregate_digest ({hb_agg_dig!r}) drifts from summary.population_aggregate_digest ({sum_agg_dig!r})")

        bc_dict = handback.get("outcome_backfill_contract")
        if isinstance(bc_dict, dict):
            if bc_dict.get("mature_population_digest") != sum_pop_dig:
                errors.append(f"outcome_backfill_contract.mature_population_digest ({bc_dict.get('mature_population_digest')!r}) drifts from summary ({sum_pop_dig!r})")
            if bc_dict.get("population_aggregate_digest") != sum_agg_dig:
                errors.append(f"outcome_backfill_contract.population_aggregate_digest ({bc_dict.get('population_aggregate_digest')!r}) drifts from summary ({sum_agg_dig!r})")

        sum_matched_mean_y = _check_strict_float(summary.get("matched_mean_y"), "benchmark_summary.matched_mean_y")
        sum_unmatched_raw = summary.get("unmatched_mean_y")
        sum_unmatched_mean_y = _check_strict_float(sum_unmatched_raw, "benchmark_summary.unmatched_mean_y") if sum_unmatched_raw is not None else None
        sum_rev_sum = _check_strict_float(summary.get("realized_revenue_sum"), "benchmark_summary.realized_revenue_sum")
        sum_mean_rev = _check_strict_float(summary.get("mean_realized_revenue"), "benchmark_summary.mean_realized_revenue")

        exp_bench: SiteScoreOpeningOutcomeBenchmarkResult | None = None
        # Every MAE and revenue check below uses these exact sums, never the rounded display values.
        exact_evidence: _ExactMaeEvidence | None = None
        if dataset_manifest is not None:
            exp_bench = evaluate_sitescore_opening_outcome_benchmark(
                records=dataset_manifest,
                prediction_receipt=receipt.get("prediction_receipt"),
                observed_at=receipt.get("observed_at") or summary.get("observed_at"),
                provenance=summary.get("provenance") or "provided_records",
                dataset_snapshot_id=summary.get("dataset_snapshot_id"),
                model_version=summary.get("model_version"),
                artifact_lineage_id=summary.get("artifact_lineage_id"),
            )
            if sum_pop_dig != exp_bench.mature_population_digest:
                errors.append(f"mature_population_digest ({sum_pop_dig!r}) does not match digest derived from authoritative dataset manifest ({exp_bench.mature_population_digest!r})")
            if sum_agg_dig != exp_bench.population_aggregate_digest:
                errors.append(f"population_aggregate_digest mismatch: declared {sum_agg_dig!r}, re-derived from authoritative dataset manifest {exp_bench.population_aggregate_digest!r}")

            if obs != exp_bench.observed_count:
                errors.append(f"summary.observed_count ({obs}) drifts from authoritative dataset manifest ({exp_bench.observed_count})")
            if elg != exp_bench.eligible_count:
                errors.append(f"summary.eligible_count ({elg}) drifts from authoritative dataset manifest ({exp_bench.eligible_count})")
            if mat != exp_bench.mature_label_count:
                errors.append(f"summary.mature_label_count ({mat}) drifts from authoritative dataset manifest ({exp_bench.mature_label_count})")
            if match_cnt != exp_bench.matched_prediction_count:
                errors.append(f"summary.matched_prediction_count ({match_cnt}) drifts from authoritative dataset manifest ({exp_bench.matched_prediction_count})")
            if m6_mat != exp_bench.m6_mature_count:
                errors.append(f"summary.m6_mature_count ({m6_mat}) drifts from authoritative dataset manifest ({exp_bench.m6_mature_count})")
            if m12_mat != exp_bench.m12_mature_count:
                errors.append(f"summary.m12_mature_count ({m12_mat}) drifts from authoritative dataset manifest ({exp_bench.m12_mature_count})")
            if bounds_cnt != exp_bench.interval_bounds_count:
                errors.append(f"summary.interval_bounds_count ({bounds_cnt}) drifts from authoritative dataset manifest ({exp_bench.interval_bounds_count})")
            if p80_cnt != exp_bench.in_p80_count:
                errors.append(f"summary.in_p80_count ({p80_cnt}) drifts from authoritative dataset manifest ({exp_bench.in_p80_count})")
            if summary.get("prediction_source_verified") is not exp_bench.prediction_source_verified:
                errors.append(f"summary.prediction_source_verified ({summary.get('prediction_source_verified')!r}) drifts from authoritative dataset manifest ({exp_bench.prediction_source_verified})")

            exp_monetary = exp_bench._serialized_monetary_aggregates()
            exp_matched_mean_y = exp_monetary["matched_mean_y"]
            exp_unmatched_mean_y = exp_monetary["unmatched_mean_y"]
            exp_rev_sum = exp_monetary["realized_revenue_sum"]
            exp_mean_rev = exp_monetary["mean_realized_revenue"]

            if sum_matched_mean_y is not None and sum_matched_mean_y != exp_matched_mean_y:
                errors.append(f"summary.matched_mean_y ({sum_matched_mean_y}) drifts from authoritative dataset manifest ({exp_matched_mean_y})")
            if sum_unmatched_mean_y is not None and sum_unmatched_mean_y != exp_unmatched_mean_y:
                errors.append(f"summary.unmatched_mean_y ({sum_unmatched_mean_y}) drifts from authoritative dataset manifest ({exp_unmatched_mean_y})")
            if sum_rev_sum is not None and sum_rev_sum != exp_rev_sum:
                errors.append(f"summary.realized_revenue_sum ({sum_rev_sum}) drifts from authoritative dataset manifest ({exp_rev_sum})")
            if sum_mean_rev is not None and sum_mean_rev != exp_mean_rev:
                errors.append(f"summary.mean_realized_revenue ({sum_mean_rev}) drifts from authoritative dataset manifest ({exp_mean_rev})")

            exp_metrics = exp_bench._serialized_metrics()
            exp_m6_cov = exp_metrics["m6_coverage_ratio"]
            exp_m12_cov = exp_metrics["m12_coverage_ratio"]
            exp_pred_cov = exp_metrics["prediction_coverage_ratio"]
            exp_bounds_cov = exp_metrics["interval_bounds_coverage_ratio"]
            exp_norm_mae = exp_metrics["normalized_mae"]
            exp_p80_cov = exp_metrics["p80_coverage"]

            if m6_cov is not None and m6_cov != exp_m6_cov:
                errors.append(f"summary.m6_coverage_ratio ({m6_cov}) drifts from authoritative dataset manifest ({exp_m6_cov})")
            if m12_cov is not None and m12_cov != exp_m12_cov:
                errors.append(f"summary.m12_coverage_ratio ({m12_cov}) drifts from authoritative dataset manifest ({exp_m12_cov})")
            if pred_cov is not None and pred_cov != exp_pred_cov:
                errors.append(f"summary.prediction_coverage_ratio ({pred_cov}) drifts from authoritative dataset manifest ({exp_pred_cov})")
            if bounds_cov is not None and bounds_cov != exp_bounds_cov:
                errors.append(f"summary.interval_bounds_coverage_ratio ({bounds_cov}) drifts from authoritative dataset manifest ({exp_bounds_cov})")
            if norm_mae is not None and norm_mae != exp_norm_mae:
                errors.append(f"summary.normalized_mae ({norm_mae}) drifts from authoritative dataset manifest ({exp_norm_mae})")
            if p80_cov is not None and p80_cov != exp_p80_cov:
                errors.append(f"summary.p80_coverage ({p80_cov}) drifts from authoritative dataset manifest ({exp_p80_cov})")

            if summary.get("calibration_summary") != exp_bench.calibration_summary:
                errors.append(f"summary.calibration_summary ({summary.get('calibration_summary')}) drifts from authoritative dataset manifest ({exp_bench.calibration_summary})")
            if summary.get("segment_metrics") != list(exp_bench.segment_metrics):
                errors.append("summary.segment_metrics drifts from authoritative dataset manifest")
            exact_evidence = exp_bench._exact_mae_evidence
            if "exact_mae_evidence" in summary and summary["exact_mae_evidence"] != exp_bench.to_dict().get("exact_mae_evidence"):
                errors.append("summary.exact_mae_evidence drifts from authoritative dataset manifest")
        elif "exact_mae_evidence" in summary:
            try:
                exact_evidence = _ExactMaeEvidence.from_payload(summary["exact_mae_evidence"])
            except ValueError as exc:
                errors.append(f"Invalid benchmark_summary.exact_mae_evidence: {exc}")
            else:
                if mat is not None:
                    errors.extend(exact_evidence.display_drifts(summary, mat))
        elif mat == 0 and m6_mat == 0 and m12_mat == 0:
            # Nothing is matched in an empty population, so every sum is exactly zero.
            no_matches = _ExactMaeMetrics(0, Fraction(0), Fraction(0))
            exact_evidence = _ExactMaeEvidence(no_matches, no_matches, no_matches, Fraction(0), {})
        else:
            errors.append(_INSUFFICIENT_EVIDENCE_ERROR)

        has_mature_population = any(count is not None and count > 0 for count in (mat, m6_mat, m12_mat))
        if not has_mature_population or (dataset_manifest is None and not lineage_governed):
            if sum_pop_dig != "UNAVAILABLE":
                errors.append(f"mature_population_digest must be 'UNAVAILABLE' when dataset snapshot is UNVERIFIED and no authoritative dataset manifest is provided (got {sum_pop_dig!r})")
            if sum_agg_dig != "UNAVAILABLE":
                errors.append(f"population_aggregate_digest must be 'UNAVAILABLE' when dataset snapshot is UNVERIFIED and no authoritative dataset manifest is provided (got {sum_agg_dig!r})")
        elif mat is not None:
            if not isinstance(sum_pop_dig, str) or not re.fullmatch(HEX64_PATTERN, sum_pop_dig):
                errors.append(f"Invalid mature_population_digest format: {sum_pop_dig!r}")
            if not isinstance(sum_agg_dig, str) or not re.fullmatch(HEX64_PATTERN, sum_agg_dig):
                errors.append(f"Invalid population_aggregate_digest format: {sum_agg_dig!r}")
            if (
                sum_pop_dig is not None
                and sum_rev_sum is not None
                and sum_matched_mean_y is not None
                and sum_unmatched_mean_y is not None
                and match_cnt is not None
            ):
                exp_agg_dig = compute_population_aggregate_digest(
                    sum_pop_dig, mat, match_cnt, sum_rev_sum, sum_matched_mean_y, sum_unmatched_mean_y
                )
                if sum_agg_dig != exp_agg_dig:
                    errors.append(f"population_aggregate_digest mismatch: declared {sum_agg_dig!r}, re-derived {exp_agg_dig!r}")

        # B3: Strict type checking and drift validation for matched_mean_y, unmatched_mean_y, realized_revenue_sum, and mean_realized_revenue
        sum_matched_mean_y = _check_strict_float(summary.get("matched_mean_y"), "benchmark_summary.matched_mean_y")
        hb_matched_mean_y = _check_strict_float(handback.get("matched_mean_y"), "handback.matched_mean_y")
        if sum_matched_mean_y is not None and sum_matched_mean_y < 0.0:
            errors.append(f"benchmark_summary.matched_mean_y cannot be negative (got {sum_matched_mean_y})")
        if hb_matched_mean_y is not None and hb_matched_mean_y < 0.0:
            errors.append(f"handback.matched_mean_y cannot be negative (got {hb_matched_mean_y})")
        if hb_matched_mean_y is not None and sum_matched_mean_y is not None:
            exp_hb_matched = _round_exact_decimal(sum_matched_mean_y, 2)
            if hb_matched_mean_y != exp_hb_matched:
                errors.append(f"handback.matched_mean_y ({hb_matched_mean_y}) drifts from summary.matched_mean_y ({exp_hb_matched})")
        if match_cnt == 0 and sum_matched_mean_y is not None and sum_matched_mean_y != 0.0:
            errors.append(f"matched_mean_y must be 0.0 when matched_prediction_count is 0 (got {sum_matched_mean_y})")

        sum_unmatched_raw = summary.get("unmatched_mean_y")
        sum_unmatched_mean_y = _check_strict_float(sum_unmatched_raw, "benchmark_summary.unmatched_mean_y") if sum_unmatched_raw is not None else None
        hb_unmatched_raw = handback.get("unmatched_mean_y")
        hb_unmatched_mean_y = _check_strict_float(hb_unmatched_raw, "handback.unmatched_mean_y") if hb_unmatched_raw is not None else None
        if sum_unmatched_mean_y is not None and sum_unmatched_mean_y < 0.0:
            errors.append(f"benchmark_summary.unmatched_mean_y cannot be negative (got {sum_unmatched_mean_y})")
        if hb_unmatched_mean_y is not None and hb_unmatched_mean_y < 0.0:
            errors.append(f"handback.unmatched_mean_y cannot be negative (got {hb_unmatched_mean_y})")
        if hb_unmatched_mean_y is not None and sum_unmatched_mean_y is not None:
            exp_hb_unmatched = _round_exact_decimal(sum_unmatched_mean_y, 2)
            if hb_unmatched_mean_y != exp_hb_unmatched:
                errors.append(f"handback.unmatched_mean_y ({hb_unmatched_mean_y}) drifts from summary.unmatched_mean_y ({exp_hb_unmatched})")
        unmatched_cnt = (mat - match_cnt) if (mat is not None and match_cnt is not None) else 0
        if unmatched_cnt == 0 and sum_unmatched_mean_y is not None and sum_unmatched_mean_y != 0.0:
            errors.append(f"unmatched_mean_y must be 0.0 when unmatched record count is 0 (got {sum_unmatched_mean_y})")

        sum_rev_sum = _check_strict_float(summary.get("realized_revenue_sum"), "benchmark_summary.realized_revenue_sum")
        sum_mean_rev = _check_strict_float(summary.get("mean_realized_revenue"), "benchmark_summary.mean_realized_revenue")
        hb_rev_sum = _check_strict_float(handback.get("realized_revenue_sum"), "handback.realized_revenue_sum")
        hb_mean_rev = _check_strict_float(handback.get("mean_realized_revenue"), "handback.mean_realized_revenue")

        if sum_rev_sum is not None and sum_rev_sum < 0.0:
            errors.append(f"benchmark_summary.realized_revenue_sum cannot be negative (got {sum_rev_sum})")
        if sum_mean_rev is not None and sum_mean_rev < 0.0:
            errors.append(f"benchmark_summary.mean_realized_revenue cannot be negative (got {sum_mean_rev})")
        if hb_rev_sum is not None and hb_rev_sum < 0.0:
            errors.append(f"handback.realized_revenue_sum cannot be negative (got {hb_rev_sum})")
        if hb_mean_rev is not None and hb_mean_rev < 0.0:
            errors.append(f"handback.mean_realized_revenue cannot be negative (got {hb_mean_rev})")

        if hb_rev_sum is not None and sum_rev_sum is not None and hb_rev_sum != sum_rev_sum:
            errors.append(f"handback.realized_revenue_sum ({hb_rev_sum}) drifts from summary.realized_revenue_sum ({sum_rev_sum})")
        if hb_mean_rev is not None and sum_mean_rev is not None and hb_mean_rev != sum_mean_rev:
            errors.append(f"handback.mean_realized_revenue ({hb_mean_rev}) drifts from summary.mean_realized_revenue ({sum_mean_rev})")

        if mat == 0:
            if sum_rev_sum is not None and sum_rev_sum != 0.0:
                errors.append(f"benchmark_summary.realized_revenue_sum must be 0.0 when mature_label_count is 0 (got {sum_rev_sum})")
            if sum_mean_rev is not None and sum_mean_rev != 0.0:
                errors.append(f"benchmark_summary.mean_realized_revenue must be 0.0 when mature_label_count is 0 (got {sum_mean_rev})")
        elif mat is not None and mat > 0:
            if exact_evidence is not None and sum_rev_sum is not None and sum_mean_rev is not None:
                exp_mean_rev = _round_exact_decimal(exact_evidence.realized_revenue_sum / mat, 2)
                if sum_mean_rev != exp_mean_rev:
                    errors.append(f"benchmark_summary.mean_realized_revenue ({sum_mean_rev}) drifts from expected mean ({exp_mean_rev}) derived from realized_revenue_sum ({sum_rev_sum}) and mature_label_count ({mat})")
                exp_rev_sum = _round_exact_decimal(exact_evidence.realized_revenue_sum, 2)
                if sum_rev_sum != exp_rev_sum:
                    errors.append(
                        f"benchmark_summary.realized_revenue_sum ({sum_rev_sum}) drifts from expected sum ({exp_rev_sum}) derived from matched and unmatched population means"
                    )
            if match_cnt == mat and sum_matched_mean_y is not None and sum_mean_rev is not None:
                exp_matched_mean = _round_exact_decimal(sum_matched_mean_y, 2)
                if sum_mean_rev != exp_matched_mean:
                    errors.append(f"benchmark_summary.mean_realized_revenue ({sum_mean_rev}) drifts from matched_mean_realized_revenue ({exp_matched_mean}) when all mature records are matched")

        # B1: Check model card digest and governed-disabled semantics if model_card_artifact is present
        art_hashes = receipt.get("artifact_hashes")
        if mc_dict is not None and isinstance(art_hashes, dict):
            recomputed_mc_hash = compute_model_card_sha256(mc_dict)
            declared_mc_hash = art_hashes.get("model_card_hash")
            if declared_mc_hash != recomputed_mc_hash:
                errors.append(f"Model card artifact hash mismatch: declared {declared_mc_hash}, recomputed {recomputed_mc_hash}")

        # Check prediction_receipt_hash binding across artifact_hashes and integrity
        pred_hash_art = art_hashes.get("prediction_receipt_hash") if isinstance(art_hashes, dict) else None
        pred_hash_int = integrity.get("prediction_receipt_hash") if isinstance(integrity, dict) else None
        pred_hash_sum = summary.get("prediction_receipt_hash")

        if rec_gate_status == "PASSED" or (rec_gov_disabled is False):
            if not pred_hash_art or pred_hash_art == "UNVERIFIED" or not re.fullmatch(HEX64_PATTERN, str(pred_hash_art)):
                errors.append(f"PASSED receipt requires authentic prediction_receipt_hash sha256 hex digest (got {pred_hash_art!r})")
            if pred_hash_art != pred_hash_int:
                errors.append(f"artifact_hashes.prediction_receipt_hash ({pred_hash_art!r}) drifts from integrity.prediction_receipt_hash ({pred_hash_int!r})")
            if pred_hash_sum is not None and pred_hash_sum != "UNVERIFIED" and pred_hash_art != pred_hash_sum:
                errors.append(f"artifact_hashes.prediction_receipt_hash ({pred_hash_art!r}) drifts from summary.prediction_receipt_hash ({pred_hash_sum!r})")

        # Check model card governed-disabled semantics
        is_rec_disabled = (rec_gov_disabled is True) or (rec_gate_status != "PASSED")
        if is_rec_disabled:
            sum_snap = summary.get("dataset_snapshot_id")
            if sum_snap not in (None, "UNAVAILABLE"):
                errors.append(f"Governed-disabled receipt requires summary.dataset_snapshot_id to be None or 'UNAVAILABLE' (got {sum_snap!r})")
            sum_ver = summary.get("model_version")
            if sum_ver not in (None, "UNVERIFIED"):
                errors.append(f"Governed-disabled receipt requires summary.model_version to be None or 'UNVERIFIED' (got {sum_ver!r})")
            sum_lin = summary.get("artifact_lineage_id")
            if sum_lin not in (None, "UNVERIFIED"):
                errors.append(f"Governed-disabled receipt requires summary.artifact_lineage_id to be None or 'UNVERIFIED' (got {sum_lin!r})")

        if mc_dict is not None and is_rec_disabled:
            mc_rel = mc_dict.get("release_status")
            if mc_rel != "GOVERNED_DISABLED":
                errors.append(f"Governed-disabled receipt requires model_card_artifact release_status to be 'GOVERNED_DISABLED' (got {mc_rel!r})")
            if mc_dict.get("validation_run_id") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card validation_run_id must be 'UNVERIFIED' (got {mc_dict.get('validation_run_id')!r})")
            if mc_dict.get("dataset_snapshot_id") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card dataset_snapshot_id must be 'UNAVAILABLE' (got {mc_dict.get('dataset_snapshot_id')!r})")
            if mc_dict.get("model_version") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card model_version must be 'UNVERIFIED' (got {mc_dict.get('model_version')!r})")
            if mc_dict.get("privacy_review") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card privacy_review must be 'UNVERIFIED' (got {mc_dict.get('privacy_review')!r})")
            if mc_dict.get("security_review") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card security_review must be 'UNVERIFIED' (got {mc_dict.get('security_review')!r})")
            mc_apps = mc_dict.get("approvals")
            if mc_apps and len(mc_apps) > 0:
                errors.append(f"Governed-disabled model card cannot contain approval records (got {len(mc_apps)} approvals)")
            if mc_dict.get("feature_set_id") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card feature_set_id must be 'UNVERIFIED' (got {mc_dict.get('feature_set_id')!r})")
            if mc_dict.get("label_set_id") != "UNVERIFIED":
                errors.append(f"Governed-disabled model card label_set_id must be 'UNVERIFIED' (got {mc_dict.get('label_set_id')!r})")
            if mc_dict.get("training_period") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card training_period must be 'UNAVAILABLE' (got {mc_dict.get('training_period')!r})")
            if mc_dict.get("validation_period") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card validation_period must be 'UNAVAILABLE' (got {mc_dict.get('validation_period')!r})")
            if mc_dict.get("algorithm") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card algorithm must be 'UNAVAILABLE' (got {mc_dict.get('algorithm')!r})")
            if mc_dict.get("baseline") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card baseline must be 'UNAVAILABLE' (got {mc_dict.get('baseline')!r})")
            if mc_dict.get("explainability_method") != "UNAVAILABLE":
                errors.append(f"Governed-disabled model card explainability_method must be 'UNAVAILABLE' (got {mc_dict.get('explainability_method')!r})")

        # B1: Reconcile model card metrics, calibration, and segment metrics against benchmark summary
        REQUIRED_METRIC_KEYS = [
            "mature_label_count", "matched_prediction_count", "m6_coverage_ratio",
            "m12_coverage_ratio", "prediction_coverage_ratio", "interval_bounds_coverage_ratio",
            "normalized_mae", "p80_coverage"
        ]
        if mc_dict is not None:
            mc_metrics = mc_dict.get("metrics_summary")
            if not isinstance(mc_metrics, dict):
                errors.append("model_card.metrics_summary must be a dictionary")
            else:
                for k in mc_metrics.keys():
                    if k not in set(REQUIRED_METRIC_KEYS):
                        errors.append(f"Forbidden or unknown metric field in model_card.metrics_summary: {k!r}")
                for k in REQUIRED_METRIC_KEYS:
                    if k not in mc_metrics:
                        errors.append(f"model_card.metrics_summary missing required metric key: {k!r}")
                    elif k in summary:
                        mc_val = _check_strict_float(mc_metrics[k], f"model_card.metrics_summary.{k}")
                        sum_val = _check_strict_float(summary[k], f"benchmark_summary.{k}")
                        if mc_val is not None and sum_val is not None and mc_val != sum_val:
                            errors.append(f"model_card.metrics_summary.{k} ({mc_val}) drifts from summary.{k} ({sum_val})")

            mc_cal = mc_dict.get("calibration_summary")
            if not isinstance(mc_cal, dict):
                errors.append("model_card.calibration_summary must be a dictionary")
            elif mc_cal != summary.get("calibration_summary"):
                errors.append("model_card.calibration_summary drifts from summary.calibration_summary")

            mc_seg = mc_dict.get("segment_metrics")
            if not isinstance(mc_seg, (list, tuple)):
                errors.append("model_card.segment_metrics must be a sequence")
            elif mc_seg != summary.get("segment_metrics"):
                errors.append("model_card.segment_metrics drifts from summary.segment_metrics")


        # Range checks for ratios and MAE
        for r_val, r_name in [
            (m6_cov, "benchmark_summary.m6_coverage_ratio"),
            (m12_cov, "benchmark_summary.m12_coverage_ratio"),
            (pred_cov, "benchmark_summary.prediction_coverage_ratio"),
            (bounds_cov, "benchmark_summary.interval_bounds_coverage_ratio"),
            (p80_cov, "benchmark_summary.p80_coverage"),
        ]:
            if r_val is not None and not (0.0 <= r_val <= 1.0):
                errors.append(f"Ratio {r_name} must be in range [0.0, 1.0] (got {r_val})")

        if norm_mae is not None and norm_mae < 0.0:
            errors.append(f"benchmark_summary.normalized_mae cannot be negative (got {norm_mae})")

        # Finiteness scan across all dictionary fields
        def _scan_finiteness(d: Any, path: str) -> None:
            if isinstance(d, dict):
                for k, v in d.items():
                    _scan_finiteness(v, f"{path}.{k}")
            elif isinstance(d, list):
                for idx, elem in enumerate(d):
                    _scan_finiteness(elem, f"{path}[{idx}]")
            elif isinstance(d, float):
                if not math.isfinite(d):
                    errors.append(f"Non-finite float value at {path}: {d}")

        _scan_finiteness(summary, "benchmark_summary")
        _scan_finiteness(handback, "handback")

        # Non-negative checks for all 8 count fields
        if obs is not None and obs < 0:
            errors.append("benchmark_summary.observed_count cannot be negative")
        if elg is not None and elg < 0:
            errors.append("benchmark_summary.eligible_count cannot be negative")
        if mat is not None and mat < 0:
            errors.append("benchmark_summary.mature_label_count cannot be negative")
        if match_cnt is not None and match_cnt < 0:
            errors.append("benchmark_summary.matched_prediction_count cannot be negative")
        if m6_mat is not None and m6_mat < 0:
            errors.append("benchmark_summary.m6_mature_count cannot be negative")
        if m12_mat is not None and m12_mat < 0:
            errors.append("benchmark_summary.m12_mature_count cannot be negative")
        if bounds_cnt is not None and bounds_cnt < 0:
            errors.append("benchmark_summary.interval_bounds_count cannot be negative")
        if p80_cnt is not None and p80_cnt < 0:
            errors.append("benchmark_summary.in_p80_count cannot be negative")

        # Natural subset hierarchy checks
        if obs is not None and elg is not None and elg > obs:
            errors.append(f"Eligible count ({elg}) cannot exceed observed count ({obs})")
        if elg is not None and mat is not None and mat > elg:
            errors.append(f"Mature label count ({mat}) cannot exceed eligible count ({elg})")
        if mat is not None and match_cnt is not None and match_cnt > mat:
            errors.append(f"Matched prediction count ({match_cnt}) cannot exceed mature label count ({mat})")
        if elg is not None and m6_mat is not None and m6_mat > elg:
            errors.append(f"M6 mature count ({m6_mat}) cannot exceed eligible count ({elg})")
        if elg is not None and m12_mat is not None and m12_mat > elg:
            errors.append(f"M12 mature count ({m12_mat}) cannot exceed eligible count ({elg})")
        if match_cnt is not None and bounds_cnt is not None and bounds_cnt > match_cnt:
            errors.append(f"Interval bounds count ({bounds_cnt}) cannot exceed matched prediction count ({match_cnt})")
        if mat is not None and bounds_cnt is not None and bounds_cnt > mat:
            errors.append(f"Interval bounds count ({bounds_cnt}) cannot exceed mature label count ({mat})")
        if bounds_cnt is not None and p80_cnt is not None and p80_cnt > bounds_cnt:
            errors.append(f"In P80 count ({p80_cnt}) cannot exceed interval bounds count ({bounds_cnt})")
        if mat is not None and p80_cnt is not None and p80_cnt > mat:
            errors.append(f"In P80 count ({p80_cnt}) cannot exceed mature label count ({mat})")

        # Re-derive ratios from numerators and denominator
        def _is_rounded_ratio_feasible(h_mat: int, mat_cnt: int, elg_cnt: int, target_cov: float) -> bool:
            _, feasible = _resolve_feasible_horizon_coverage_exact(
                h_mat, mat_cnt, elg_cnt, target_cov, Fraction(0),
            )
            return feasible

        if mat is not None and mat > 0:
            if m6_mat is not None and m6_cov is not None:
                if elg is None or elg == mat:
                    if m6_cov != round(m6_mat / mat, 4):
                        errors.append(f"m6_coverage_ratio ({m6_cov}) drifts from re-derived ({round(m6_mat / mat, 4)})")
                elif not _is_rounded_ratio_feasible(m6_mat, mat, elg, m6_cov):
                    errors.append(f"m6_coverage_ratio ({m6_cov}) is infeasible for m6_mature_count ({m6_mat}), mature_label_count ({mat}), eligible_count ({elg})")
            if m12_mat is not None and m12_cov is not None:
                if elg is None or elg == mat:
                    if m12_cov != round(m12_mat / mat, 4):
                        errors.append(f"m12_coverage_ratio ({m12_cov}) drifts from re-derived ({round(m12_mat / mat, 4)})")
                elif not _is_rounded_ratio_feasible(m12_mat, mat, elg, m12_cov):
                    errors.append(f"m12_coverage_ratio ({m12_cov}) is infeasible for m12_mature_count ({m12_mat}), mature_label_count ({mat}), eligible_count ({elg})")
            if match_cnt is not None and pred_cov is not None and pred_cov != round(match_cnt / mat, 4):
                errors.append(f"prediction_coverage_ratio ({pred_cov}) drifts from re-derived ({round(match_cnt / mat, 4)})")
            if bounds_cnt is not None and bounds_cov is not None and bounds_cov != round(bounds_cnt / mat, 4):
                errors.append(f"interval_bounds_coverage_ratio ({bounds_cov}) drifts from re-derived ({round(bounds_cnt / mat, 4)})")
            if p80_cnt is not None and p80_cov is not None and p80_cov != round(p80_cnt / mat, 4):
                errors.append(f"p80_coverage ({p80_cov}) drifts from re-derived ({round(p80_cnt / mat, 4)})")
        elif mat == 0:
            for r_val, r_name in [(m6_cov, "m6_coverage_ratio"), (m12_cov, "m12_coverage_ratio"), (pred_cov, "prediction_coverage_ratio"), (bounds_cov, "interval_bounds_coverage_ratio"), (p80_cov, "p80_coverage")]:
                if r_val is not None and r_val != 0.0:
                    errors.append(f"Ratio {r_name} must be 0.0 when mature_label_count is 0 (got {r_val})")

        # Cross-validation of duplicated fields in top-level handback and benchmark_summary.handback_payload
        hb_obs = _check_strict_int(handback.get("observed_count"), "handback.observed_count")
        hb_elg = _check_strict_int(handback.get("eligible_count"), "handback.eligible_count")
        hb_mat = _check_strict_int(handback.get("mature_label_count"), "handback.mature_label_count")
        hb_match = _check_strict_int(handback.get("matched_prediction_count"), "handback.matched_prediction_count")
        hb_m6_mat = _check_strict_int(handback.get("m6_mature_count"), "handback.m6_mature_count")
        hb_m12_mat = _check_strict_int(handback.get("m12_mature_count"), "handback.m12_mature_count")
        hb_bounds_cnt = _check_strict_int(handback.get("interval_bounds_count"), "handback.interval_bounds_count")
        hb_p80_cnt = _check_strict_int(handback.get("in_p80_count"), "handback.in_p80_count")

        hb_m6 = _check_strict_float(handback.get("m6_coverage_ratio"), "handback.m6_coverage_ratio")
        hb_m12 = _check_strict_float(handback.get("m12_coverage_ratio"), "handback.m12_coverage_ratio")
        hb_pred = _check_strict_float(handback.get("prediction_coverage_ratio"), "handback.prediction_coverage_ratio")
        hb_bounds = _check_strict_float(handback.get("interval_bounds_coverage_ratio"), "handback.interval_bounds_coverage_ratio")
        hb_p80 = _check_strict_float(handback.get("p80_coverage"), "handback.p80_coverage")
        hb_mae = _check_strict_float(handback.get("normalized_mae"), "handback.normalized_mae")
        hb_gov_disabled = _check_strict_bool(handback.get("governed_disabled"), "handback.governed_disabled")

        if hb_obs != obs:
            errors.append(f"handback.observed_count ({hb_obs}) drifts from summary.observed_count ({obs})")
        if hb_elg != elg:
            errors.append(f"handback.eligible_count ({hb_elg}) drifts from summary.eligible_count ({elg})")
        if hb_mat != mat:
            errors.append(f"handback.mature_label_count ({hb_mat}) drifts from summary.mature_label_count ({mat})")
        if hb_match != match_cnt:
            errors.append(f"handback.matched_prediction_count ({hb_match}) drifts from summary.matched_prediction_count ({match_cnt})")
        if hb_m6_mat != m6_mat:
            errors.append(f"handback.m6_mature_count ({hb_m6_mat}) drifts from summary.m6_mature_count ({m6_mat})")
        if hb_m12_mat != m12_mat:
            errors.append(f"handback.m12_mature_count ({hb_m12_mat}) drifts from summary.m12_mature_count ({m12_mat})")
        if hb_bounds_cnt != bounds_cnt:
            errors.append(f"handback.interval_bounds_count ({hb_bounds_cnt}) drifts from summary.interval_bounds_count ({bounds_cnt})")
        if hb_p80_cnt != p80_cnt:
            errors.append(f"handback.in_p80_count ({hb_p80_cnt}) drifts from summary.in_p80_count ({p80_cnt})")

        if hb_m6 != m6_cov:
            errors.append(f"handback.m6_coverage_ratio ({hb_m6}) drifts from summary.m6_coverage_ratio ({m6_cov})")
        if hb_m12 != m12_cov:
            errors.append(f"handback.m12_coverage_ratio ({hb_m12}) drifts from summary.m12_coverage_ratio ({m12_cov})")
        if hb_pred != pred_cov:
            errors.append(f"handback.prediction_coverage_ratio ({hb_pred}) drifts from summary.prediction_coverage_ratio ({pred_cov})")
        if hb_bounds != bounds_cov:
            errors.append(f"handback.interval_bounds_coverage_ratio ({hb_bounds}) drifts from summary.interval_bounds_coverage_ratio ({bounds_cov})")
        if hb_p80 != p80_cov:
            errors.append(f"handback.p80_coverage ({hb_p80}) drifts from summary.p80_coverage ({p80_cov})")
        if hb_mae != norm_mae:
            errors.append(f"handback.normalized_mae ({hb_mae}) drifts from summary.normalized_mae ({norm_mae})")

        # B2: Complete deep equality check between top-level handback and benchmark_summary.handback_payload
        if handback != handback_in_summary:
            errors.append("benchmark_summary.handback_payload drifts from handback")
            for k in sorted(set(handback.keys()) | set(handback_in_summary.keys())):
                if handback.get(k) != handback_in_summary.get(k):
                    errors.append(f"benchmark_summary.handback_payload.{k} ({handback_in_summary.get(k)}) drifts from handback.{k} ({handback.get(k)})")

        # B2: Validate strict True for all handback/receipt-required booleans in governed-disabled state
        if is_rec_disabled:
            if handback.get("handback_required") is not True:
                errors.append(f"Governed-disabled receipt requires handback.handback_required to be True (got {handback.get('handback_required')!r})")
            if handback.get("governed_disabled") is not True:
                errors.append(f"Governed-disabled receipt requires handback.governed_disabled to be True (got {handback.get('governed_disabled')!r})")
            if handback.get("backfill_receipt_required") is not True:
                errors.append(f"Governed-disabled receipt requires handback.backfill_receipt_required to be True (got {handback.get('backfill_receipt_required')!r})")

        # B4 & B3: Validate missing_labels_delta
        if mat is not None:
            exp_missing_delta = max(0, ACTIVATION_THRESHOLD - mat)
            hb_missing_delta = _check_strict_int(handback.get("missing_labels_delta"), "handback.missing_labels_delta")
            if hb_missing_delta is not None and hb_missing_delta != exp_missing_delta:
                errors.append(f"handback.missing_labels_delta ({hb_missing_delta}) drifts from re-derived ({exp_missing_delta})")

        hb_reasons = handback.get("reasons")
        if is_rec_disabled:
            if not isinstance(hb_reasons, (list, tuple)) or len(hb_reasons) == 0:
                errors.append("Governed-disabled receipt requires a non-empty handback.reasons list")
            else:
                for r_idx, r_item in enumerate(hb_reasons):
                    if not isinstance(r_item, str) or not r_item.strip():
                        errors.append(f"handback.reasons[{r_idx}] must be a non-empty string")
                    elif "Gate 2 passed" in r_item or "no work is required" in r_item or "evidence is active" in r_item:
                        errors.append(f"handback.reasons[{r_idx}] contains contradictory active status text: {r_item!r}")

        hb_action = handback.get("handback_action")
        if not isinstance(hb_action, str) or not hb_action.strip():
            errors.append("handback.handback_action must be a non-empty string")
        elif is_rec_disabled:
            if "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001" not in hb_action or "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001" not in hb_action:
                errors.append("handback.handback_action must identify both governed task IDs 'ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001' and 'ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001'")
            if "because no work is required" in hb_action or "Gate 2 passed" in hb_action:
                errors.append(f"handback.handback_action contains contradictory active status text: {hb_action!r}")

        hb_backfill_task = handback.get("backfill_task_id")
        if hb_backfill_task != "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001":
            errors.append(f"handback.backfill_task_id must be 'ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001' (got {hb_backfill_task!r})")

        hb_pred_task = handback.get("prediction_source_task_id")
        if hb_pred_task != "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001":
            errors.append(f"handback.prediction_source_task_id must be 'ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001' (got {hb_pred_task!r})")

        # Check duplicate counts and fields in outcome_backfill_contract
        bc = handback.get("outcome_backfill_contract")
        if not isinstance(bc, dict):
            errors.append("handback.outcome_backfill_contract must be a dictionary")
        else:
            if is_rec_disabled:
                if bc.get("receipt_required") is not True:
                    errors.append(f"Governed-disabled receipt requires outcome_backfill_contract.receipt_required to be True (got {bc.get('receipt_required')!r})")
                for placeholder_key, expected_placeholder in [
                    ("source_identity", "UNVERIFIED"),
                    ("query_id", "UNVERIFIED"),
                    ("dataset_snapshot_hash", "UNVERIFIED"),
                    ("lineage_id", "UNVERIFIED"),
                    ("freshness_timestamp", "UNVERIFIED"),
                    ("evidence_owner", "UNVERIFIED"),
                    ("required_source_identity", "authoritative_opening_outcome_m6_m12_store_ledger"),
                    ("required_query_id", "sitescore_authoritative_m6_m12_outcome_query_v1"),
                ]:
                    val = bc.get(placeholder_key)
                    if val != expected_placeholder:
                        errors.append(f"Governed-disabled outcome_backfill_contract.{placeholder_key} must be {expected_placeholder!r} (got {val!r})")
            if bc.get("task_id") != "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001":
                errors.append(f"outcome_backfill_contract.task_id must be 'ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001' (got {bc.get('task_id')!r})")
            if bc.get("owner") != "Human/Ops":
                errors.append(f"outcome_backfill_contract.owner must be 'Human/Ops' (got {bc.get('owner')!r})")

            # B2: Pin and validate authoritative outcome backfill contract definitions
            EXPECTED_ELIGIBILITY_DEF = "is_training_eligible IS True or eligible IS True"
            EXPECTED_MATURITY_DEF = MATURITY_90D_DEFINITION
            EXPECTED_M6_MATURITY_DEF = "store_age_days >= 180 AND realized_180d_net_revenue IS NOT NULL AND realized_180d_net_revenue >= 0"
            EXPECTED_M12_MATURITY_DEF = "store_age_days >= 365 AND realized_365d_net_revenue IS NOT NULL AND realized_365d_net_revenue >= 0"

            allowed_queries = {build_discovery_inventory_sql(has_predictions_table=flag) for flag in (False, True)}
            contract_query = bc.get("discovery_inventory_query")
            if contract_query not in allowed_queries or handback.get("discovery_inventory_query") != contract_query:
                errors.append("discovery_inventory_query must match the canonical inventory query in both handback locations")

            if bc.get("eligibility_definition") != EXPECTED_ELIGIBILITY_DEF:
                errors.append(f"outcome_backfill_contract.eligibility_definition mismatch: got {bc.get('eligibility_definition')!r}, expected {EXPECTED_ELIGIBILITY_DEF!r}")
            if bc.get("maturity_definition") != EXPECTED_MATURITY_DEF:
                errors.append(f"outcome_backfill_contract.maturity_definition mismatch: got {bc.get('maturity_definition')!r}, expected {EXPECTED_MATURITY_DEF!r}")
            if bc.get("m6_maturity_definition") != EXPECTED_M6_MATURITY_DEF:
                errors.append(f"outcome_backfill_contract.m6_maturity_definition mismatch: got {bc.get('m6_maturity_definition')!r}, expected {EXPECTED_M6_MATURITY_DEF!r}")
            if bc.get("m12_maturity_definition") != EXPECTED_M12_MATURITY_DEF:
                errors.append(f"outcome_backfill_contract.m12_maturity_definition mismatch: got {bc.get('m12_maturity_definition')!r}, expected {EXPECTED_M12_MATURITY_DEF!r}")

            req_bc_fields = {
                "authoritative_source_identity", "query_id", "dataset_snapshot_hash",
                "artifact_lineage_id", "evidence_owner", "source_freshness_timestamp",
                "maturity_definition", "opened_on", "store_age_days", "90d_days",
                "label_covered_days", "label_maturity_time",
                "realized_90d_net_revenue", "m6_maturity_definition", "m12_maturity_definition", "realized_180d_net_revenue",
                "realized_365d_net_revenue", "observed_count", "eligible_count",
                "m6_mature_count", "m12_mature_count", "matched_prediction_count",
                "interval_bounds_count", "in_p80_count"
            }
            bc_req = bc.get("required_fields")
            if not isinstance(bc_req, (list, tuple)) or not req_bc_fields.issubset(set(bc_req if isinstance(bc_req, (list, tuple)) else [])):
                errors.append(f"outcome_backfill_contract.required_fields must contain all required fields (missing: {req_bc_fields - set(bc_req if isinstance(bc_req, (list, tuple)) else [])})")

            if bc.get("observed_count") != obs:
                errors.append(f"outcome_backfill_contract.observed_count ({bc.get('observed_count')}) drifts from summary.observed_count ({obs})")
            if bc.get("eligible_count") != elg:
                errors.append(f"outcome_backfill_contract.eligible_count ({bc.get('eligible_count')}) drifts from summary.eligible_count ({elg})")
            if bc.get("mature_count") != mat:
                errors.append(f"outcome_backfill_contract.mature_count ({bc.get('mature_count')}) drifts from summary.mature_label_count ({mat})")
            if bc.get("matched_prediction_count") != match_cnt:
                errors.append(f"outcome_backfill_contract.matched_prediction_count ({bc.get('matched_prediction_count')}) drifts from summary.matched_prediction_count ({match_cnt})")
            if bc.get("m6_mature_count") != m6_mat:
                errors.append(f"outcome_backfill_contract.m6_mature_count ({bc.get('m6_mature_count')}) drifts from summary.m6_mature_count ({m6_mat})")
            if bc.get("m12_mature_count") != m12_mat:
                errors.append(f"outcome_backfill_contract.m12_mature_count ({bc.get('m12_mature_count')}) drifts from summary.m12_mature_count ({m12_mat})")
            if bc.get("interval_bounds_count") != bounds_cnt:
                errors.append(f"outcome_backfill_contract.interval_bounds_count ({bc.get('interval_bounds_count')}) drifts from summary.interval_bounds_count ({bounds_cnt})")
            if bc.get("in_p80_count") != p80_cnt:
                errors.append(f"outcome_backfill_contract.in_p80_count ({bc.get('in_p80_count')}) drifts from summary.in_p80_count ({p80_cnt})")

        # Check prediction_source_contract
        psc = handback.get("prediction_source_contract")
        if not isinstance(psc, dict):
            errors.append("handback.prediction_source_contract must be a dictionary")
        else:
            if is_rec_disabled and psc.get("receipt_required") is not True:
                errors.append(f"Governed-disabled receipt requires prediction_source_contract.receipt_required to be True (got {psc.get('receipt_required')!r})")
            if psc.get("task_id") != "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001":
                errors.append(f"prediction_source_contract.task_id must be 'ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001' (got {psc.get('task_id')!r})")
            if psc.get("owner") != "SiteScore Platform Team":
                errors.append(f"prediction_source_contract.owner must be 'SiteScore Platform Team' (got {psc.get('owner')!r})")
            req_psc_fields = {"predicted_revenue", "p10", "p90", "dataset_snapshot_id", "model_version", "artifact_lineage_id"}
            psc_req = psc.get("required_fields")
            if not isinstance(psc_req, (list, tuple)) or not req_psc_fields.issubset(set(psc_req if isinstance(psc_req, (list, tuple)) else [])):
                errors.append(f"prediction_source_contract.required_fields must contain all required fields (missing: {req_psc_fields - set(psc_req if isinstance(psc_req, (list, tuple)) else [])})")

        # B3: Universal scan for forbidden synthetic horizon calibration fields across all structures
        FORBIDDEN_HORIZON_KEYS = {
            "m1_interval_mae", "m3_interval_mae", "m6_interval_mae", "m12_interval_mae",
            "m1_mae", "m3_mae"
        }
        def _scan_forbidden_horizon_keys(obj: Any, path: str) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k in FORBIDDEN_HORIZON_KEYS or (isinstance(k, str) and re.search(r"^m\d+_interval_mae$", k)):
                        errors.append(f"Forbidden or unsupported synthetic horizon calibration field at {path}.{k}: {k!r}")
                    _scan_forbidden_horizon_keys(v, f"{path}.{k}")
            elif isinstance(obj, (list, tuple)):
                for idx, item in enumerate(obj):
                    _scan_forbidden_horizon_keys(item, f"{path}[{idx}]")

        _scan_forbidden_horizon_keys(receipt, "receipt")
        if mc_dict is not None:
            _scan_forbidden_horizon_keys(mc_dict, "model_card")

        FORBIDDEN_CALIBRATION_KEYS = FORBIDDEN_HORIZON_KEYS
        REQUIRED_CALIBRATION_KEYS = {
            "measured_90d_mae",
            "matched_prediction_count",
            "matched_mean_realized_revenue",
            "prediction_coverage_ratio",
            "interval_bounds_coverage_ratio",
            "p80_coverage_ratio",
            "mean_realized_revenue",
        }
        ALLOWED_CALIBRATION_KEYS = REQUIRED_CALIBRATION_KEYS | {
            "unmatched_mean_realized_revenue",
            "measured_m6_mae",
            "measured_m12_mae",
            "m6_matched_prediction_count",
            "m12_matched_prediction_count",
            "m6_prediction_coverage_ratio",
            "m12_prediction_coverage_ratio",
            "m6_normalized_mae",
            "m12_normalized_mae",
        }
        def _check_calibration_summary(cal_dict: Any, location_name: str) -> None:
            if not isinstance(cal_dict, dict):
                errors.append(f"{location_name} must be a dictionary (got {type(cal_dict).__name__}: {cal_dict!r})")
                return
            if not REQUIRED_CALIBRATION_KEYS.issubset(set(cal_dict.keys())) or not set(cal_dict.keys()).issubset(ALLOWED_CALIBRATION_KEYS):
                errors.append(
                    f"{location_name} keys must match allowed set (missing: {REQUIRED_CALIBRATION_KEYS - set(cal_dict.keys())!r}, extra: {set(cal_dict.keys()) - ALLOWED_CALIBRATION_KEYS!r})"
                )
            for k, v in cal_dict.items():
                if k in FORBIDDEN_CALIBRATION_KEYS:
                    errors.append(f"Forbidden or unsupported synthetic horizon calibration field in {location_name}: {k!r}")
                elif k == "unmatched_mean_realized_revenue":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None:
                        if flt < 0.0:
                            errors.append(f"{location_name}.unmatched_mean_realized_revenue cannot be negative (got {flt})")
                        if sum_unmatched_mean_y is not None:
                            exp_cal_unmatched = _round_exact_decimal(sum_unmatched_mean_y, 2)
                            if flt != exp_cal_unmatched:
                                errors.append(f"{location_name}.unmatched_mean_realized_revenue ({flt}) drifts from summary.unmatched_mean_y ({exp_cal_unmatched})")
                elif k in ("measured_m6_mae", "measured_m12_mae"):
                    if v is not None:
                        flt = _check_strict_float(v, f"{location_name}.{k}")
                        if flt is not None and flt < 0.0:
                            errors.append(f"{location_name}.{k} cannot be negative (got {flt})")
                elif k in ("m6_prediction_coverage_ratio", "m12_prediction_coverage_ratio"):
                    if v is not None:
                        flt = _check_strict_float(v, f"{location_name}.{k}")
                        if flt is not None and not (0.0 <= flt <= 1.0):
                            errors.append(f"{location_name}.{k} ratio must be in range [0.0, 1.0] (got {flt})")
                elif k in ("m6_normalized_mae", "m12_normalized_mae"):
                    if v is not None:
                        flt = _check_strict_float(v, f"{location_name}.{k}")
                        if flt is not None and flt < 0.0:
                            errors.append(f"{location_name}.{k} cannot be negative (got {flt})")
                elif k in ("m6_matched_prediction_count", "m12_matched_prediction_count"):
                    if v is not None:
                        cal_h_cnt = _check_strict_int(v, f"{location_name}.{k}")
                        if cal_h_cnt is not None:
                            h_mat = m6_mat if k == "m6_matched_prediction_count" else m12_mat
                            h_cov_key = "m6_prediction_coverage_ratio" if k == "m6_matched_prediction_count" else "m12_prediction_coverage_ratio"
                            if cal_h_cnt < 0:
                                errors.append(f"{location_name}.{k} cannot be negative (got {cal_h_cnt})")
                            if h_mat is not None and cal_h_cnt > h_mat:
                                errors.append(f"{location_name}.{k} ({cal_h_cnt}) cannot exceed {k.split('_')[0]}_mature_count ({h_mat})")
                            h_cov_raw = cal_dict.get(h_cov_key)
                            if not isinstance(h_cov_raw, bool) and _is_finite_float(h_cov_raw):
                                h_cov_flt = float(h_cov_raw)
                                if h_mat == 0 and h_cov_flt != 0.0:
                                    errors.append(f"{location_name}.{h_cov_key} ({h_cov_flt}) must be 0.0 when {k.split('_')[0]}_mature_count is 0")
                                elif h_mat is not None and h_mat > 0 and h_cov_flt != round(cal_h_cnt / h_mat, 4):
                                    errors.append(f"{location_name}.{h_cov_key} ({h_cov_flt}) drifts from re-derived ({round(cal_h_cnt / h_mat, 4)})")
                if k == "measured_90d_mae":
                    if match_cnt == 0:
                        if v is not None:
                            errors.append(f"{location_name}.measured_90d_mae must be None when matched_prediction_count is 0 (got {v})")
                    else:
                        flt = _check_strict_float(v, f"{location_name}.{k}")
                        if flt is not None:
                            if flt < 0.0:
                                errors.append(f"{location_name}.measured_90d_mae cannot be negative (got {flt})")
                            if exact_evidence is not None:
                                exact_90d = exact_evidence.matched_90d
                                if exact_90d.mae_exact is None:
                                    errors.append(
                                        f"{location_name}.measured_90d_mae must be None when exact evidence has 0 matched predictions (got {flt})"
                                    )
                                else:
                                    exp_mae_2d = _round_exact_decimal(exact_90d.mae_exact, 2)
                                    if flt != exp_mae_2d:
                                        errors.append(
                                            f"{location_name}.measured_90d_mae ({flt}) drifts from expected MAE ({exp_mae_2d}) derived from exact evidence"
                                        )
                                    if exact_90d.mean_y_exact == 0 and exact_90d.mae_exact > 0 and norm_mae is not None and norm_mae != 999.0:
                                        errors.append(
                                            f"{location_name}.measured_90d_mae ({flt}) with zero matched_mean_y requires fail-closed normalized_mae 999.0 (got {norm_mae})"
                                        )
                elif k == "matched_prediction_count":
                    cal_cnt = _check_strict_int(v, f"{location_name}.{k}")
                    if cal_cnt is not None and match_cnt is not None and cal_cnt != match_cnt:
                        errors.append(f"{location_name}.matched_prediction_count ({cal_cnt}) drifts from summary.matched_prediction_count ({match_cnt})")
                elif k == "prediction_coverage_ratio":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None and not (0.0 <= flt <= 1.0):
                        errors.append(f"{location_name}.{k} ratio must be in range [0.0, 1.0] (got {flt})")
                    if flt is not None and pred_cov is not None and flt != pred_cov:
                        errors.append(f"{location_name}.prediction_coverage_ratio ({flt}) drifts from summary.prediction_coverage_ratio ({pred_cov})")
                elif k == "interval_bounds_coverage_ratio":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None and not (0.0 <= flt <= 1.0):
                        errors.append(f"{location_name}.{k} ratio must be in range [0.0, 1.0] (got {flt})")
                    if flt is not None and bounds_cov is not None and flt != bounds_cov:
                        errors.append(f"{location_name}.interval_bounds_coverage_ratio ({flt}) drifts from summary.interval_bounds_coverage_ratio ({bounds_cov})")
                elif k == "p80_coverage_ratio":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None and not (0.0 <= flt <= 1.0):
                        errors.append(f"{location_name}.{k} ratio must be in range [0.0, 1.0] (got {flt})")
                    if flt is not None and p80_cov is not None and flt != p80_cov:
                        errors.append(f"{location_name}.p80_coverage_ratio ({flt}) drifts from summary.p80_coverage ({p80_cov})")
                elif k == "matched_mean_realized_revenue":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None:
                        if flt < 0.0:
                            errors.append(f"{location_name}.matched_mean_realized_revenue cannot be negative (got {flt})")
                        if sum_matched_mean_y is not None:
                            exp_cal_matched = _round_exact_decimal(sum_matched_mean_y, 2)
                            if flt != exp_cal_matched:
                                errors.append(f"{location_name}.matched_mean_realized_revenue ({flt}) drifts from summary.matched_mean_y ({exp_cal_matched})")
                elif k == "mean_realized_revenue":
                    flt = _check_strict_float(v, f"{location_name}.{k}")
                    if flt is not None:
                        if flt < 0.0:
                            errors.append(f"{location_name}.mean_realized_revenue cannot be negative (got {flt})")
                        if mat == 0 and flt != 0.0:
                            errors.append(f"{location_name}.mean_realized_revenue must be 0.0 when mature_label_count is 0 (got {flt})")
                        elif mat is not None and mat > 0 and match_cnt == mat and sum_matched_mean_y is not None:
                            exp_cal_mean = _round_exact_decimal(sum_matched_mean_y, 2)
                            if flt != exp_cal_mean:
                                errors.append(f"{location_name}.mean_realized_revenue ({flt}) drifts from matched_mean_realized_revenue ({exp_cal_mean}) when all mature records are matched")

        _check_calibration_summary(summary.get("calibration_summary"), "summary.calibration_summary")
        if handback.get("calibration_summary") is not None:
            _check_calibration_summary(handback.get("calibration_summary"), "handback.calibration_summary")
        if handback_in_summary.get("calibration_summary") is not None:
            _check_calibration_summary(handback_in_summary.get("calibration_summary"), "handback_payload.calibration_summary")
        if mc_dict is not None:
            _check_calibration_summary(mc_dict.get("calibration_summary"), "model_card.calibration_summary")

        REQUIRED_SEGMENT_KEYS = {"segment_name", "segment_value", "record_count", "metrics"}
        REQUIRED_SEGMENT_METRIC_KEYS = {"mae", "m6_coverage", "m12_coverage", "prediction_coverage"}

        def _validate_segment_metrics(seg_list: Any, location_name: str) -> None:
            if not isinstance(seg_list, (list, tuple)):
                errors.append(f"{location_name} must be a sequence (got {type(seg_list).__name__}: {seg_list!r})")
                return

            if mat is not None and mat > 0 and not seg_list:
                errors.append(f"{location_name} cannot be empty when mature_label_count is {mat} (> 0)")
                return

            partitions: dict[str, list[dict[str, Any]]] = {}
            for idx, seg in enumerate(seg_list):
                if not isinstance(seg, dict):
                    errors.append(f"{location_name}[{idx}] must be a dictionary (got {type(seg).__name__}: {seg!r})")
                    continue
                if set(seg.keys()) != REQUIRED_SEGMENT_KEYS:
                    errors.append(f"{location_name}[{idx}] keys must match required set (got {set(seg.keys())!r})")
                seg_name = seg.get("segment_name")
                if not isinstance(seg_name, str) or not seg_name:
                    errors.append(f"{location_name}[{idx}].segment_name must be a non-empty string")
                    seg_name = "UNKNOWN"
                if not isinstance(seg.get("segment_value"), str) or not seg.get("segment_value"):
                    errors.append(f"{location_name}[{idx}].segment_value must be a non-empty string")
                seg_cnt = _check_strict_int(seg.get("record_count"), f"{location_name}[{idx}].record_count")
                if seg_cnt is not None:
                    if seg_cnt <= 0:
                        errors.append(f"{location_name}[{idx}].record_count ({seg_cnt}) must be positive (> 0)")
                    if mat is not None and seg_cnt > mat:
                        errors.append(f"{location_name}[{idx}].record_count ({seg_cnt}) exceeds mature_label_count ({mat})")
                    if mat == 0 and seg_cnt > 0:
                        errors.append(f"{location_name}[{idx}].record_count ({seg_cnt}) > 0 when mature_label_count is 0")

                metrics = seg.get("metrics")
                if not isinstance(metrics, dict):
                    errors.append(f"{location_name}[{idx}].metrics must be a dictionary (got {type(metrics).__name__}: {metrics!r})")
                    continue
                if set(metrics.keys()) != REQUIRED_SEGMENT_METRIC_KEYS:
                    errors.append(f"{location_name}[{idx}].metrics keys must match required set (got {set(metrics.keys())!r})")
                for mk, mv in metrics.items():
                    if mk == "mae":
                        flt = _check_strict_float(mv, f"{location_name}[{idx}].metrics.{mk}")
                        if flt is not None and flt < 0.0:
                            errors.append(f"{location_name}[{idx}].metrics.{mk} cannot be negative (got {flt})")
                    elif mk in {"m6_coverage", "m12_coverage", "prediction_coverage"}:
                        flt = _check_strict_float(mv, f"{location_name}[{idx}].metrics.{mk}")
                        if flt is not None and not (0.0 <= flt <= 1.0):
                            errors.append(f"{location_name}[{idx}].metrics.{mk} must be in range [0.0, 1.0] (got {flt})")

                partitions.setdefault(seg_name, []).append(seg)

            if mat is not None and mat > 0 and "target_format_code" not in partitions:
                errors.append(f"{location_name} must contain canonical partition 'target_format_code' when mature_label_count > 0")

            for seg_name, segs in partitions.items():
                seen_vals = set()
                tot_seg_cnt = 0
                for seg in segs:
                    v_str = str(seg.get("segment_value"))
                    if v_str in seen_vals:
                        errors.append(f"Duplicate segment_value {v_str!r} in {location_name} for partition {seg_name!r}")
                    seen_vals.add(v_str)
                    tot_seg_cnt += int(seg.get("record_count", 0))

                if mat is not None:
                    if tot_seg_cnt != mat:
                        errors.append(f"{location_name} partition {seg_name!r} total segment record_count ({tot_seg_cnt}) does not match mature_label_count ({mat})")

                if mat is not None and mat > 0:
                    w_m6 = sum(int(s.get("record_count", 0)) * float(s.get("metrics", {}).get("m6_coverage", 0.0)) for s in segs) / mat
                    if m6_cov is not None and abs(round(w_m6, 4) - m6_cov) > 0.001:
                        errors.append(f"{location_name} partition {seg_name!r} weighted m6_coverage ({round(w_m6, 4)}) drifts from summary.m6_coverage_ratio ({m6_cov})")

                    w_m12 = sum(int(s.get("record_count", 0)) * float(s.get("metrics", {}).get("m12_coverage", 0.0)) for s in segs) / mat
                    if m12_cov is not None and abs(round(w_m12, 4) - m12_cov) > 0.001:
                        errors.append(f"{location_name} partition {seg_name!r} weighted m12_coverage ({round(w_m12, 4)}) drifts from summary.m12_coverage_ratio ({m12_cov})")

                    w_pred = sum(int(s.get("record_count", 0)) * float(s.get("metrics", {}).get("prediction_coverage", 0.0)) for s in segs) / mat
                    if pred_cov is not None and abs(round(w_pred, 4) - pred_cov) > 0.001:
                        errors.append(f"{location_name} partition {seg_name!r} weighted prediction_coverage ({round(w_pred, 4)}) drifts from summary.prediction_coverage_ratio ({pred_cov})")

                    seg_matched_counts = []
                    for s in segs:
                        seg_rc = int(s.get("record_count", 0))
                        seg_pred_cov = float(s.get("metrics", {}).get("prediction_coverage", 0.0))
                        exact_segment = (
                            exact_evidence.segments.get(str(s.get("segment_value")))
                            if exact_evidence is not None and seg_name == "target_format_code"
                            else None
                        )
                        if exact_segment is not None and seg_rc > 0 and round(exact_segment.count / seg_rc, 4) == seg_pred_cov:
                            seg_matched_counts.append(exact_segment.count)
                        else:
                            seg_matched_counts.append(round(seg_rc * seg_pred_cov))
                    tot_matched = sum(seg_matched_counts)
                    if tot_matched > 0:
                        if exact_evidence is None:
                            continue  # insufficient evidence is already reported
                        w_mae_exact = sum(
                            (
                                Fraction(c) * (_to_exact_decimal_fraction(s.get("metrics", {}).get("mae", 0.0)) or Fraction(0))
                                for c, s in zip(seg_matched_counts, segs, strict=True)
                            ),
                            Fraction(0),
                        ) / tot_matched
                        w_mae_2d = _round_exact_decimal(w_mae_exact, 2)
                        exp_main_mae_exact = exact_evidence.matched_90d.mae_exact
                        if exp_main_mae_exact is None:
                            errors.append(
                                f"{location_name} partition {seg_name!r} weighted segment MAE ({w_mae_2d}) drifts from main MAE (None)"
                            )
                        elif abs(w_mae_exact - exp_main_mae_exact) > Fraction(1, 200):
                            errors.append(
                                f"{location_name} partition {seg_name!r} weighted segment MAE ({w_mae_2d}) drifts from main MAE ({_round_exact_decimal(exp_main_mae_exact, 2)})"
                            )
                    else:
                        for s in segs:
                            if s.get("metrics", {}).get("mae") != 0.0:
                                errors.append(f"{location_name} partition {seg_name!r} segment MAE must be 0.0 when prediction_coverage is 0")

        _validate_segment_metrics(summary.get("segment_metrics"), "summary.segment_metrics")
        if handback.get("segment_metrics") is not None:
            _validate_segment_metrics(handback.get("segment_metrics"), "handback.segment_metrics")
        if handback_in_summary.get("segment_metrics") is not None:
            _validate_segment_metrics(handback_in_summary.get("segment_metrics"), "handback_payload.segment_metrics")
        if mc_dict is not None:
            _validate_segment_metrics(mc_dict.get("segment_metrics"), "model_card.segment_metrics")

        # Check artifact_hashes dictionary & hashes
        ALLOWED_ARTIFACT_HASHES_KEYS = {"handback_hash", "model_card_hash", "prediction_receipt_hash"}
        REQUIRED_ARTIFACT_HASHES_KEYS = {"handback_hash", "model_card_hash"} | ({"prediction_receipt_hash"} if rec_gate_status == "PASSED" else set())

        art_hashes = receipt.get("artifact_hashes")
        if not isinstance(art_hashes, dict):
            errors.append("Missing or invalid artifact_hashes dictionary")
        else:
            for k in art_hashes.keys():
                if k not in ALLOWED_ARTIFACT_HASHES_KEYS:
                    errors.append(f"Forbidden or unknown field in artifact_hashes: {k!r}")
            for k in REQUIRED_ARTIFACT_HASHES_KEYS:
                if k not in art_hashes:
                    errors.append(f"Missing required field in artifact_hashes: {k!r}")

            hb_hash = art_hashes.get("handback_hash")
            mc_hash = art_hashes.get("model_card_hash")
            pred_hash = art_hashes.get("prediction_receipt_hash")
            if not isinstance(hb_hash, str) or not re.fullmatch(HEX64_PATTERN, hb_hash):
                errors.append(f"Invalid artifact_hashes.handback_hash format: {hb_hash!r}")
            if not isinstance(mc_hash, str) or not re.fullmatch(HEX64_PATTERN, mc_hash):
                errors.append(f"Invalid artifact_hashes.model_card_hash format: {mc_hash!r}")
            if pred_hash is not None and pred_hash != "UNVERIFIED" and (not isinstance(pred_hash, str) or not re.fullmatch(HEX64_PATTERN, pred_hash)):
                errors.append(f"Invalid artifact_hashes.prediction_receipt_hash format: {pred_hash!r}")

            expected_hb_hash = compute_handback_sha256(handback)
            if hb_hash != expected_hb_hash:
                errors.append(f"Artifact handback hash mismatch: declared {hb_hash}, recomputed {expected_hb_hash}")

        # Check integrity envelope & cross-check with artifact_hashes
        ALLOWED_INTEGRITY_KEYS = {"content_sha256", "handback_hash", "model_card_hash", "prediction_receipt_hash"}
        REQUIRED_INTEGRITY_KEYS = {"content_sha256", "handback_hash", "model_card_hash"} | ({"prediction_receipt_hash"} if rec_gate_status == "PASSED" else set())

        if not isinstance(integrity, dict):
            errors.append("Missing or invalid integrity dictionary")
        else:
            for k in integrity.keys():
                if k not in ALLOWED_INTEGRITY_KEYS:
                    errors.append(f"Forbidden or unknown field in integrity: {k!r}")
            for k in REQUIRED_INTEGRITY_KEYS:
                if k not in integrity:
                    errors.append(f"Missing required field in integrity: {k!r}")

            int_hb_hash = integrity.get("handback_hash")
            int_mc_hash = integrity.get("model_card_hash")
            int_pred_hash = integrity.get("prediction_receipt_hash")

            if not isinstance(int_hb_hash, str) or not re.fullmatch(HEX64_PATTERN, int_hb_hash):
                errors.append(f"Invalid integrity.handback_hash format: {int_hb_hash!r}")
            if not isinstance(int_mc_hash, str) or not re.fullmatch(HEX64_PATTERN, int_mc_hash):
                errors.append(f"Invalid integrity.model_card_hash format: {int_mc_hash!r}")
            if int_pred_hash is not None and int_pred_hash != "UNVERIFIED" and (not isinstance(int_pred_hash, str) or not re.fullmatch(HEX64_PATTERN, int_pred_hash)):
                errors.append(f"Invalid integrity.prediction_receipt_hash format: {int_pred_hash!r}")

            if isinstance(art_hashes, dict):
                if int_hb_hash != art_hashes.get("handback_hash"):
                    errors.append(f"Integrity handback_hash drift: integrity {int_hb_hash}, artifact_hashes {art_hashes.get('handback_hash')}")
                if int_mc_hash != art_hashes.get("model_card_hash"):
                    errors.append(f"Integrity model_card_hash drift: integrity {int_mc_hash}, artifact_hashes {art_hashes.get('model_card_hash')}")
                if int_pred_hash != art_hashes.get("prediction_receipt_hash"):
                    errors.append(f"Integrity prediction_receipt_hash drift: integrity {int_pred_hash}, artifact_hashes {art_hashes.get('prediction_receipt_hash')}")

        # Derive verifier lineage strictly from authenticated prediction-source evidence.
        lineage_governed = False
        sum_snap = summary.get("dataset_snapshot_id")
        sum_ver = summary.get("model_version")
        sum_lin = summary.get("artifact_lineage_id")

        if rec_prov in ("authenticated_governed_records", "pg16_query", "pg16_prediction_query", "authenticated_prediction_registry"):
            if exp_bench is not None and dataset_manifest is not None:
                from models.sitescore.prediction_source import verify_sitescore_prediction_source
                source_rows, source_receipt = _read_source_rows(dataset_manifest, receipt.get("prediction_receipt"))
                verif_res = verify_sitescore_prediction_source(
                    source_rows,
                    prediction_receipt=source_receipt,
                    expected_snapshot_id=str(sum_snap) if sum_snap and sum_snap not in ("UNAVAILABLE", "UNVERIFIED") else None,
                    expected_model_version=str(sum_ver) if sum_ver and sum_ver not in ("UNAVAILABLE", "UNVERIFIED") else None,
                    expected_lineage_id=str(sum_lin) if sum_lin and sum_lin not in ("UNAVAILABLE", "UNVERIFIED") else None,
                    provenance=str(rec_prov or "authenticated_governed_records"),
                )
                # The verdict is re-derived from the same evaluation as every other manifest figure.
                lineage_governed = exp_bench.prediction_source_verified
                # A receipt that neither carries a prediction source nor claims one reports its absence
                # truthfully; lineage stays ungoverned, so only a disabled verdict can pass below.
                claims_source = source_receipt is not None or summary.get("prediction_source_verified") is not False
                if not verif_res.is_valid and claims_source:
                    for err in verif_res.errors:
                        errors.append(f"Prediction source verification failed: {err}")
            elif summary.get("prediction_source_verified") is True or (summary.get("is_gate2_passed") is True and mc_dict is not None and mc_dict.get("release_status") == "DEV"):
                lineage_governed = True

        # Check model_card_artifact if passed to verifier
        if model_card_artifact is not None:
            mc_dict = model_card_artifact.to_dict() if hasattr(model_card_artifact, "to_dict") else model_card_artifact
            if not isinstance(mc_dict, dict):
                errors.append("model_card_artifact must be a dictionary or ModelCard instance")
            else:
                recomputed_mc_hash = compute_model_card_sha256(mc_dict)
                declared_mc_hash = art_hashes.get("model_card_hash") if isinstance(art_hashes, dict) else None
                if declared_mc_hash != recomputed_mc_hash:
                    errors.append(f"Model card artifact hash mismatch: declared {declared_mc_hash}, recomputed {recomputed_mc_hash}")

                if not lineage_governed:
                    if mc_dict.get("release_status") not in (None, "GOVERNED_DISABLED"):
                        errors.append(f"model_card.release_status must be 'GOVERNED_DISABLED' when lineage is not governed (got {mc_dict.get('release_status')!r})")
                    if mc_dict.get("is_approved") is True:
                        errors.append("model_card.is_approved must be False when lineage is not governed")
                    for unv_key in ("validation_run_id", "feature_set_id", "label_set_id", "privacy_review", "security_review"):
                        val = mc_dict.get(unv_key)
                        if val not in (None, "UNVERIFIED", "UNAVAILABLE"):
                            errors.append(f"model_card.{unv_key} must be 'UNVERIFIED' when lineage is not governed (got {val!r})")
                    if mc_dict.get("approvals"):
                        errors.append("model_card.approvals must be empty when lineage is not governed")

        # Provenance, reason_code, status, and threshold validation & cross-checks
        ALLOWED_PROVENANCES = {"no_source", "unreachable_db", "provided_records", "pg16_query", "pg16_prediction_query", "authenticated_governed_records", "authenticated_prediction_registry"}
        rec_prov = receipt.get("provenance")
        sum_prov = summary.get("provenance")
        hb_prov = handback.get("provenance")
        if rec_prov not in ALLOWED_PROVENANCES:
            errors.append(f"Invalid top-level provenance: {rec_prov!r}")
        if sum_prov not in ALLOWED_PROVENANCES:
            errors.append(f"Invalid summary provenance: {sum_prov!r}")
        if rec_prov != sum_prov:
            errors.append(f"top-level provenance ({rec_prov}) drifts from summary.provenance ({sum_prov})")
        if hb_prov is not None and hb_prov != rec_prov:
            errors.append(f"handback.provenance ({hb_prov}) drifts from top-level provenance ({rec_prov})")

        ALLOWED_REASON_CODES = {
            "DB_INVENTORY_UNREACHABLE",
            "NO_SOURCE_INVENTORY",
            "UNAUTHENTICATED_PROVENANCE",
            "MISSING_GOVERNED_LINEAGE",
            "MATURE_LABELS_BELOW_THRESHOLD",
            "PREDICTION_EVIDENCE_MISSING",
            "M6_M12_COVERAGE_INSUFFICIENT",
            "INTERVAL_BOUNDS_MISSING",
            "NORMALIZED_MAE_EXCEEDED",
            "GATE2_CRITERIA_MET",
            "GOVERNED_DISABLED",
        }
        sum_reason = summary.get("reason_code")
        hb_reason = handback.get("reason_code")
        if sum_reason not in ALLOWED_REASON_CODES:
            errors.append(f"Invalid summary.reason_code: {sum_reason!r}")
        if hb_reason not in ALLOWED_REASON_CODES:
            errors.append(f"Invalid handback.reason_code: {hb_reason!r}")
        if sum_reason != hb_reason:
            errors.append(f"handback.reason_code ({hb_reason}) drifts from summary.reason_code ({sum_reason})")

        ALLOWED_STATUSES = {"ACTIVE", "GOVERNED_DISABLED"}
        sum_status = summary.get("status")
        if sum_status not in ALLOWED_STATUSES:
            errors.append(f"Invalid summary.status: {sum_status!r}")

        act_thresh = _check_strict_int(summary.get("activation_threshold"), "benchmark_summary.activation_threshold")
        if act_thresh is not None and act_thresh != ACTIVATION_THRESHOLD:
            errors.append(f"benchmark_summary.activation_threshold ({act_thresh}) drifts from governed constant ({ACTIVATION_THRESHOLD})")

        hb_act_thresh = _check_strict_int(handback.get("activation_threshold"), "handback.activation_threshold")
        if hb_act_thresh is not None and hb_act_thresh != ACTIVATION_THRESHOLD:
            errors.append(f"handback.activation_threshold ({hb_act_thresh}) drifts from governed constant ({ACTIVATION_THRESHOLD})")

        min_cov_thresh = _check_strict_float(summary.get("min_coverage_threshold"), "benchmark_summary.min_coverage_threshold")
        if min_cov_thresh is not None and min_cov_thresh != MIN_COVERAGE_THRESHOLD:
            errors.append(f"benchmark_summary.min_coverage_threshold ({min_cov_thresh}) drifts from governed constant ({MIN_COVERAGE_THRESHOLD})")

        max_mae_thresh = _check_strict_float(summary.get("max_mae_threshold"), "benchmark_summary.max_mae_threshold")
        if max_mae_thresh is not None and max_mae_thresh != MAX_MAE_THRESHOLD:
            errors.append(f"benchmark_summary.max_mae_threshold ({max_mae_thresh}) drifts from governed constant ({MAX_MAE_THRESHOLD})")

        act_thresh_val = ACTIVATION_THRESHOLD
        min_cov_thresh_val = MIN_COVERAGE_THRESHOLD
        max_mae_thresh_val = MAX_MAE_THRESHOLD

        exact_pred_cov: float | Fraction | None = (
            (Fraction(match_cnt, mat) if (mat is not None and mat > 0 and match_cnt is not None) else pred_cov)
            if pred_cov is not None
            else None
        )
        exact_m6_cov: float | Fraction | None = (
            (
                exp_bench._m6_coverage_ratio_exact
                if exp_bench is not None and exp_bench._m6_coverage_ratio_exact is not None
                else Fraction(m6_mat, mat)
                if (mat is not None and mat > 0 and m6_mat is not None and (elg is None or elg == mat))
                else m6_cov
            )
            if m6_cov is not None
            else None
        )
        exact_m12_cov: float | Fraction | None = (
            (
                exp_bench._m12_coverage_ratio_exact
                if exp_bench is not None and exp_bench._m12_coverage_ratio_exact is not None
                else Fraction(m12_mat, mat)
                if (mat is not None and mat > 0 and m12_mat is not None and (elg is None or elg == mat))
                else m12_cov
            )
            if m12_cov is not None
            else None
        )
        exact_bounds_cov: float | Fraction | None = (
            (Fraction(bounds_cnt, mat) if (mat is not None and mat > 0 and bounds_cnt is not None) else bounds_cov)
            if bounds_cov is not None
            else None
        )
        exact_p80_cov: float | Fraction | None = (
            (Fraction(p80_cnt, mat) if (mat is not None and mat > 0 and p80_cnt is not None) else p80_cov)
            if p80_cov is not None
            else None
        )
        if exact_evidence is None:
            # The verdict cannot be re-derived, so do not report the declared one as contradicted.
            return _rejected_receipt(errors)

        gate2_eval = _evaluate_gate2_thresholds(
            provenance=rec_prov,
            lineage_governed=lineage_governed,
            mature_label_count=mat,
            m6_mature_count=m6_mat,
            m12_mature_count=m12_mat,
            prediction_coverage_ratio=exact_pred_cov,
            m6_prediction_coverage_ratio=_exact_horizon_pred_cov(exact_evidence.m6, m6_mat),
            m12_prediction_coverage_ratio=_exact_horizon_pred_cov(exact_evidence.m12, m12_mat),
            m6_coverage_ratio=exact_m6_cov,
            m12_coverage_ratio=exact_m12_cov,
            interval_bounds_coverage_ratio=exact_bounds_cov,
            p80_coverage=exact_p80_cov,
            normalized_mae=exact_evidence.matched_90d.normalized_mae_exact,
            m6_normalized_mae=exact_evidence.m6.normalized_mae_exact,
            m12_normalized_mae=exact_evidence.m12.normalized_mae_exact,
            activation_threshold=act_thresh_val,
            min_coverage_threshold=min_cov_thresh_val,
            max_mae_threshold=max_mae_thresh_val,
        )
        expected_gate2_passed = gate2_eval.gate2_passed
        expected_reason_code = gate2_eval.reason_code

        if sum_reason != expected_reason_code:
            errors.append(f"summary.reason_code mismatch: declared {sum_reason!r}, re-derived {expected_reason_code!r}")
        if hb_reason != expected_reason_code:
            errors.append(f"handback.reason_code mismatch: declared {hb_reason!r}, re-derived {expected_reason_code!r}")

        expected_gov_disabled = not expected_gate2_passed
        if rec_gov_disabled != expected_gov_disabled:
            errors.append(f"is_governed_disabled mismatch: declared {rec_gov_disabled}, re-derived {expected_gov_disabled}")
        if hb_gov_disabled != expected_gov_disabled:
            errors.append(f"handback.governed_disabled mismatch: declared {hb_gov_disabled}, re-derived {expected_gov_disabled}")

        expected_gate_status = "PASSED" if expected_gate2_passed else "REJECTED_GOVERNED_DISABLED"
        if rec_gate_status != expected_gate_status:
            errors.append(f"gate_status mismatch: declared {rec_gate_status!r}, re-derived {expected_gate_status!r}")

        expected_sum_status = "ACTIVE" if expected_gate2_passed else "GOVERNED_DISABLED"
        if sum_status != expected_sum_status:
            errors.append(f"summary.status mismatch: declared {sum_status!r}, re-derived {expected_sum_status!r}")

        is_gate2_passed = _check_strict_bool(summary.get("is_gate2_passed"), "benchmark_summary.is_gate2_passed")
        if is_gate2_passed is not None and expected_gate2_passed != is_gate2_passed:
            errors.append(f"is_gate2_passed mismatch: declared {is_gate2_passed}, re-derived {expected_gate2_passed}")

        exp_reasons = []
        if expected_reason_code == "DB_INVENTORY_UNREACHABLE":
            err_msg = f": {rec_db_err}" if rec_db_err else ""
            exp_reasons.append(f"PostgreSQL model-ready inventory database query failed{err_msg}")
            exp_hb_action = "Restore PostgreSQL database connection and provide authoritative outcome backfill (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) receipts."
        elif expected_reason_code == "NO_SOURCE_INVENTORY":
            exp_reasons.append("No database connection or candidate site records were provided")
            exp_hb_action = "Provide authoritative outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) with true M6/M12 realized net revenue, interval bounds, and lineage."
        elif expected_reason_code == "UNAUTHENTICATED_PROVENANCE":
            exp_reasons.append("Provided records are unauthenticated / non-governed activation input")
            exp_hb_action = "Provide authenticated governed PostgreSQL inventory records with outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001)."
        elif expected_reason_code == "MISSING_GOVERNED_LINEAGE":
            if (
                not hb_reasons
                or not isinstance(hb_reasons[0], str)
                or not hb_reasons[0].startswith("Missing governed dataset snapshot or model/artifact lineage")
                or "requires authoritative prediction-source resolver ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001" not in hb_reasons[0]
            ):
                errors.append(f"handback.reasons mismatch for reason_code 'MISSING_GOVERNED_LINEAGE': declared {hb_reasons!r}")
            exp_reasons = list(hb_reasons) if isinstance(hb_reasons, (list, tuple)) else []
            exp_hb_action = "Provide complete governed dataset snapshot ID/hash and model/artifact lineage resolved via outcome backfill receipt (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source receipt (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001)."
        else:
            exp_reasons.extend(gate2_eval.threshold_reasons)
            exp_hb_action = (
                f"Provide >= {act_thresh_val} mature opening outcome labels with complete "
                f"M6 (180d) and M12 (365d) post-opening transaction history, actual p10/p90 interval bounds, and model predictions "
                f"via outcome backfill (ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001) and prediction-source (ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001) receipts."
            )

        if is_rec_disabled:
            if handback.get("reasons") != exp_reasons:
                errors.append(f"handback.reasons mismatch for reason_code {sum_reason!r}: declared {handback.get('reasons')!r}, expected {exp_reasons!r}")
            if handback.get("handback_action") != exp_hb_action:
                errors.append(f"handback.handback_action mismatch for reason_code {sum_reason!r}: declared {handback.get('handback_action')!r}, expected {exp_hb_action!r}")

        if not expected_gate2_passed:
            if rec_gate_status == "PASSED" or rec_gov_disabled is False or sum_status == "ACTIVE":
                errors.append("Forged ACTIVE or PASSED verdict detected on unverified/failing receipt")

    except Exception as exc:
        errors.append(f"Unhandled exception during receipt verification: {exc}")

    if errors:
        return _rejected_receipt(errors)

    return Gate2ReceiptVerificationResult(True, "RECEIPT_VALIDATED", ())


_ALLOWED_GOVERNED_PROVENANCES = (
    "authenticated_governed_records",
    "pg16_query",
    "pg16_prediction_query",
    "authenticated_prediction_registry",
)


def _is_strict_int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _is_strict_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _is_strict_bool(val: Any) -> bool | None:
    return val if isinstance(val, bool) else None


def _exact_horizon_pred_cov(metrics: _ExactMaeMetrics, h_mat: int | None) -> Fraction | None:
    if h_mat is None:
        return None
    return Fraction(metrics.count, h_mat) if h_mat > 0 else Fraction(0)


def _resolve_feasible_horizon_coverage_exact(
    h_mat: int,
    mat: int,
    elg: int,
    declared_cov: float,
    min_cov_exact: Fraction,
) -> tuple[Fraction | None, bool]:
    """Return (exact_ratio_if_decidable, is_feasible) for a horizon coverage ratio against mat/elg bounds."""
    if mat == 0:
        return (Fraction(0), True) if declared_cov == 0.0 else (None, False)
    if elg == mat:
        if declared_cov != round(h_mat / mat, 4):
            return (None, False)
        return (Fraction(h_mat, mat), True)

    lo = max(0, h_mat - (elg - mat))
    hi = min(h_mat, mat)
    if lo > hi:
        return (None, False)

    # round(k / mat, 4) is non-decreasing in k; binary-search exact feasible range [k_min, k_max].
    left, right = lo, hi
    while left < right:
        mid = (left + right) // 2
        if round(mid / mat, 4) < declared_cov:
            left = mid + 1
        else:
            right = mid
    k_min = left
    if round(k_min / mat, 4) != declared_cov:
        return (None, False)

    left, right = k_min, hi
    while left < right:
        mid = (left + right + 1) // 2
        if round(mid / mat, 4) > declared_cov:
            right = mid - 1
        else:
            left = mid
    k_max = left

    if Fraction(k_min, mat) >= min_cov_exact:
        return (Fraction(k_min, mat), True)
    if Fraction(k_max, mat) < min_cov_exact:
        return (Fraction(k_max, mat), True)
    # Rounding spans the threshold boundary ambiguously without a manifest.
    return (None, True)


def _format_exact_mae_observed(exact: Fraction, max_mae_exact: Fraction) -> str:
    base = f"{float(exact):.3f}"
    if exact > max_mae_exact and Fraction(Decimal(base)) <= max_mae_exact:
        return f"{base} (exact: {exact} > {float(max_mae_exact):.3f})"
    return base


def _format_exact_cov_observed(exact: Fraction, min_cov_exact: Fraction) -> str:
    base = f"{float(exact):.1%}"
    if exact < min_cov_exact and Fraction(Decimal(base.rstrip("%"))) / 100 >= min_cov_exact:
        return f"{base} (exact: {exact} < {float(min_cov_exact):.1%})"
    return base


@dataclass(frozen=True)
class Gate2ReportItemVerdict:
    """Single-item verdict for Gate 2 Markdown reporting."""

    status: str
    observed: str
    passed: bool | None


@dataclass(frozen=True)
class Gate2ReportEvaluation:
    """Unified exact Gate 2 evaluation backing Markdown evidence reports."""

    effective_gate_status: str
    effective_is_governed_disabled: bool
    effective_handback_required: bool
    effective_reason_code: str
    declared_gate_status: str
    declared_reason_code: str
    is_evidence_trusted: bool
    trust_errors: tuple[str, ...]
    mature_labels: Gate2ReportItemVerdict
    matched_predictions: Gate2ReportItemVerdict
    prediction_coverage_90d: Gate2ReportItemVerdict
    m6_prediction_coverage: Gate2ReportItemVerdict
    m12_prediction_coverage: Gate2ReportItemVerdict
    interval_bounds_coverage: Gate2ReportItemVerdict
    m6_horizon_coverage: Gate2ReportItemVerdict
    m12_horizon_coverage: Gate2ReportItemVerdict
    p80_coverage: Gate2ReportItemVerdict
    normalized_mae_90d: Gate2ReportItemVerdict
    m6_normalized_mae: Gate2ReportItemVerdict
    m12_normalized_mae: Gate2ReportItemVerdict
    normalized_mae_summary: Gate2ReportItemVerdict


def _untrusted_report_evaluation(
    *,
    declared_gate_status: str,
    declared_reason_code: str,
    trust_errors: Sequence[str],
    effective_reason_code: str = "UNTRUSTED_EVIDENCE",
) -> Gate2ReportEvaluation:
    unverified = Gate2ReportItemVerdict("UNVERIFIED (UNTRUSTED_EVIDENCE)", "UNVERIFIED", None)
    info_unverified = Gate2ReportItemVerdict("INFO", "UNVERIFIED", None)
    return Gate2ReportEvaluation(
        effective_gate_status="REJECTED_GOVERNED_DISABLED",
        effective_is_governed_disabled=True,
        effective_handback_required=True,
        effective_reason_code=effective_reason_code,
        declared_gate_status=declared_gate_status,
        declared_reason_code=declared_reason_code,
        is_evidence_trusted=False,
        trust_errors=tuple(trust_errors),
        mature_labels=unverified,
        matched_predictions=info_unverified,
        prediction_coverage_90d=unverified,
        m6_prediction_coverage=unverified,
        m12_prediction_coverage=unverified,
        interval_bounds_coverage=unverified,
        m6_horizon_coverage=unverified,
        m12_horizon_coverage=unverified,
        p80_coverage=unverified,
        normalized_mae_90d=unverified,
        m6_normalized_mae=unverified,
        m12_normalized_mae=unverified,
        normalized_mae_summary=unverified,
    )


def evaluate_sitescore_gate2_receipt_for_report(
    receipt: Mapping[str, Any],
    *,
    dataset_manifest: Sequence[dict[str, Any]] | None = None,
) -> Gate2ReportEvaluation:
    """Evaluate a Gate 2 receipt strictly from exact evidence and _evaluate_gate2_thresholds for reporting."""
    if not isinstance(receipt, Mapping):
        return _untrusted_report_evaluation(
            declared_gate_status="UNKNOWN",
            declared_reason_code="",
            trust_errors=("Receipt must be a mapping",),
        )

    declared_gate_status = str(receipt.get("gate_status", "UNKNOWN"))
    summary = receipt.get("benchmark_summary")
    handback = receipt.get("handback")
    declared_reason_code = str(handback.get("reason_code", "")) if isinstance(handback, dict) else ""

    trust_errors: list[str] = []
    if not isinstance(summary, dict):
        return _untrusted_report_evaluation(
            declared_gate_status=declared_gate_status,
            declared_reason_code=declared_reason_code,
            trust_errors=("benchmark_summary must be a dictionary",),
        )
    if not isinstance(handback, dict):
        return _untrusted_report_evaluation(
            declared_gate_status=declared_gate_status,
            declared_reason_code=declared_reason_code,
            trust_errors=("handback must be a dictionary",),
        )

    # 1. Integrity envelope and cross-field consistency.
    integrity = receipt.get("integrity")
    if not isinstance(integrity, dict) or not integrity.get("content_sha256"):
        trust_errors.append("Missing integrity.content_sha256")
    else:
        try:
            expected_sha = compute_gate2_receipt_sha256(dict(receipt))
            if integrity["content_sha256"] != expected_sha:
                trust_errors.append(
                    f"Integrity hash mismatch: declared {integrity['content_sha256']}, recomputed {expected_sha}"
                )
        except Exception as exc:
            trust_errors.append(f"Integrity hash computation failed: {exc}")

    handback_in_summary = summary.get("handback_payload")
    if not isinstance(handback_in_summary, dict) or handback != handback_in_summary:
        trust_errors.append("benchmark_summary.handback_payload drifts from handback")

    art_hashes = receipt.get("artifact_hashes")
    if isinstance(art_hashes, dict) and "handback_hash" in art_hashes:
        try:
            expected_hb_hash = compute_handback_sha256(handback)
        except Exception as exc:
            trust_errors.append(f"Handback hash computation failed: {exc}")
        else:
            if art_hashes.get("handback_hash") != expected_hb_hash:
                trust_errors.append("artifact_hashes.handback_hash mismatch")
            if isinstance(integrity, dict) and integrity.get("handback_hash") != art_hashes.get("handback_hash"):
                trust_errors.append("integrity.handback_hash drifts from artifact_hashes.handback_hash")

    rec_prov = receipt.get("provenance")
    sum_prov = summary.get("provenance")
    hb_prov = handback.get("provenance")
    if rec_prov != sum_prov or (hb_prov is not None and hb_prov != rec_prov):
        trust_errors.append("Provenance drifts across receipt, benchmark_summary, and handback")

    # Always evaluate against governed constants; reject tampered thresholds.
    act_thresh = _is_strict_int(summary.get("activation_threshold"))
    if act_thresh is None or act_thresh != ACTIVATION_THRESHOLD:
        trust_errors.append(
            f"benchmark_summary.activation_threshold ({summary.get('activation_threshold')!r}) drifts from governed constant ({ACTIVATION_THRESHOLD})"
        )
    min_cov_thresh = _is_strict_float(summary.get("min_coverage_threshold"))
    if min_cov_thresh is None or min_cov_thresh != MIN_COVERAGE_THRESHOLD:
        trust_errors.append(
            f"benchmark_summary.min_coverage_threshold ({summary.get('min_coverage_threshold')!r}) drifts from governed constant ({MIN_COVERAGE_THRESHOLD})"
        )
    max_mae_thresh = _is_strict_float(summary.get("max_mae_threshold"))
    if max_mae_thresh is None or max_mae_thresh != MAX_MAE_THRESHOLD:
        trust_errors.append(
            f"benchmark_summary.max_mae_threshold ({summary.get('max_mae_threshold')!r}) drifts from governed constant ({MAX_MAE_THRESHOLD})"
        )

    # 2. Strict count & ratio validation.
    count_keys = (
        "observed_count",
        "eligible_count",
        "mature_label_count",
        "matched_prediction_count",
        "m6_mature_count",
        "m12_mature_count",
        "interval_bounds_count",
        "in_p80_count",
    )
    counts: dict[str, int] = {}
    for key in count_keys:
        val = _is_strict_int(summary.get(key))
        if val is None or val < 0:
            trust_errors.append(f"Invalid benchmark_summary.{key}: {summary.get(key)!r}")
        else:
            counts[key] = val
            hb_val = _is_strict_int(handback.get(key))
            if hb_val is None or hb_val != val:
                trust_errors.append(f"handback.{key} ({handback.get(key)!r}) drifts from summary.{key} ({val})")

    obs = counts.get("observed_count")
    elg = counts.get("eligible_count")
    mat = counts.get("mature_label_count")
    match_cnt = counts.get("matched_prediction_count")
    m6_mat = counts.get("m6_mature_count")
    m12_mat = counts.get("m12_mature_count")
    bounds_cnt = counts.get("interval_bounds_count")
    p80_cnt = counts.get("in_p80_count")

    if obs is not None and elg is not None and elg > obs:
        trust_errors.append(f"eligible_count ({elg}) exceeds observed_count ({obs})")
    if elg is not None and mat is not None and mat > elg:
        trust_errors.append(f"mature_label_count ({mat}) exceeds eligible_count ({elg})")
    if mat is not None and match_cnt is not None and match_cnt > mat:
        trust_errors.append(f"matched_prediction_count ({match_cnt}) exceeds mature_label_count ({mat})")
    if elg is not None and m6_mat is not None and m6_mat > elg:
        trust_errors.append(f"m6_mature_count ({m6_mat}) exceeds eligible_count ({elg})")
    if elg is not None and m12_mat is not None and m12_mat > elg:
        trust_errors.append(f"m12_mature_count ({m12_mat}) exceeds eligible_count ({elg})")
    if match_cnt is not None and bounds_cnt is not None and bounds_cnt > match_cnt:
        trust_errors.append(f"interval_bounds_count ({bounds_cnt}) exceeds matched_prediction_count ({match_cnt})")
    if mat is not None and bounds_cnt is not None and bounds_cnt > mat:
        trust_errors.append(f"interval_bounds_count ({bounds_cnt}) exceeds mature_label_count ({mat})")
    if bounds_cnt is not None and p80_cnt is not None and p80_cnt > bounds_cnt:
        trust_errors.append(f"in_p80_count ({p80_cnt}) exceeds interval_bounds_count ({bounds_cnt})")
    if mat is not None and p80_cnt is not None and p80_cnt > mat:
        trust_errors.append(f"in_p80_count ({p80_cnt}) exceeds mature_label_count ({mat})")

    ratio_keys = (
        "prediction_coverage_ratio",
        "interval_bounds_coverage_ratio",
        "m6_coverage_ratio",
        "m12_coverage_ratio",
        "p80_coverage",
    )
    ratios: dict[str, float] = {}
    for key in ratio_keys:
        val = _is_strict_float(summary.get(key))
        if val is None or not (0.0 <= val <= 1.0):
            trust_errors.append(f"Invalid benchmark_summary.{key}: {summary.get(key)!r}")
        else:
            ratios[key] = val
    norm_mae_declared = _is_strict_float(summary.get("normalized_mae"))
    if norm_mae_declared is None or norm_mae_declared < 0.0:
        trust_errors.append(f"Invalid benchmark_summary.normalized_mae: {summary.get('normalized_mae')!r}")

    min_cov_exact = _to_exact_decimal_fraction(MIN_COVERAGE_THRESHOLD)
    max_mae_exact = _to_exact_decimal_fraction(MAX_MAE_THRESHOLD)
    assert min_cov_exact is not None and max_mae_exact is not None

    exact_m6_cov: Fraction | None = None
    exact_m12_cov: Fraction | None = None
    if mat is not None:
        if mat > 0:
            for r_key, num in (
                ("prediction_coverage_ratio", match_cnt),
                ("interval_bounds_coverage_ratio", bounds_cnt),
                ("p80_coverage", p80_cnt),
            ):
                if num is not None and r_key in ratios and ratios[r_key] != round(num / mat, 4):
                    trust_errors.append(f"{r_key} ({ratios[r_key]}) drifts from re-derived ({round(num / mat, 4)})")
        else:
            for r_key in ratio_keys:
                if r_key in ratios and ratios[r_key] != 0.0:
                    trust_errors.append(f"{r_key} ({ratios[r_key]}) must be 0.0 when mature_label_count is 0")

        if dataset_manifest is None and elg is not None:
            if m6_mat is not None and "m6_coverage_ratio" in ratios:
                exact_m6_cov, m6_feas = _resolve_feasible_horizon_coverage_exact(
                    m6_mat, mat, elg, ratios["m6_coverage_ratio"], min_cov_exact,
                )
                if not m6_feas:
                    trust_errors.append(
                        f"m6_coverage_ratio ({ratios['m6_coverage_ratio']}) is infeasible for m6_mature_count ({m6_mat}), mature_label_count ({mat}), eligible_count ({elg})"
                    )
            if m12_mat is not None and "m12_coverage_ratio" in ratios:
                exact_m12_cov, m12_feas = _resolve_feasible_horizon_coverage_exact(
                    m12_mat, mat, elg, ratios["m12_coverage_ratio"], min_cov_exact,
                )
                if not m12_feas:
                    trust_errors.append(
                        f"m12_coverage_ratio ({ratios['m12_coverage_ratio']}) is infeasible for m12_mature_count ({m12_mat}), mature_label_count ({mat}), eligible_count ({elg})"
                    )

    # 3. Resolve exact evidence (manifest vs no-manifest).
    exp_bench: SiteScoreOpeningOutcomeBenchmarkResult | None = None
    exact_evidence: _ExactMaeEvidence | None = None
    if dataset_manifest is not None:
        try:
            exp_bench = evaluate_sitescore_opening_outcome_benchmark(
                records=dataset_manifest,
                prediction_receipt=receipt.get("prediction_receipt"),
                observed_at=receipt.get("observed_at") or summary.get("observed_at"),
                provenance=str(sum_prov or "provided_records"),
                dataset_snapshot_id=summary.get("dataset_snapshot_id"),
                model_version=summary.get("model_version"),
                artifact_lineage_id=summary.get("artifact_lineage_id"),
            )
        except Exception as exc:
            trust_errors.append(f"Authoritative dataset manifest evaluation failed: {exc}")
        else:
            if summary.get("mature_population_digest") != exp_bench.mature_population_digest:
                trust_errors.append("mature_population_digest drifts from authoritative dataset manifest")
            if summary.get("population_aggregate_digest") != exp_bench.population_aggregate_digest:
                trust_errors.append("population_aggregate_digest drifts from authoritative dataset manifest")
            for key in count_keys:
                if counts.get(key) != getattr(exp_bench, key):
                    trust_errors.append(
                        f"summary.{key} ({counts.get(key)}) drifts from authoritative dataset manifest ({getattr(exp_bench, key)})"
                    )
            exp_metrics = exp_bench._serialized_metrics()
            for key in (*ratio_keys, "normalized_mae"):
                if summary.get(key) != exp_metrics[key]:
                    trust_errors.append(
                        f"summary.{key} ({summary.get(key)!r}) drifts from authoritative dataset manifest ({exp_metrics[key]!r})"
                    )
            if summary.get("prediction_source_verified") is not exp_bench.prediction_source_verified:
                trust_errors.append("summary.prediction_source_verified drifts from authoritative dataset manifest")
            if summary.get("calibration_summary") != exp_bench.calibration_summary:
                trust_errors.append("summary.calibration_summary drifts from authoritative dataset manifest")
            if summary.get("segment_metrics") != list(exp_bench.segment_metrics):
                trust_errors.append("summary.segment_metrics drifts from authoritative dataset manifest")
            if "exact_mae_evidence" in summary and summary["exact_mae_evidence"] != exp_bench.to_dict().get("exact_mae_evidence"):
                trust_errors.append("summary.exact_mae_evidence drifts from authoritative dataset manifest")
            if not trust_errors:
                exact_evidence = exp_bench._exact_mae_evidence
                exact_m6_cov = exp_bench._m6_coverage_ratio_exact
                exact_m12_cov = exp_bench._m12_coverage_ratio_exact
    else:
        calibration = summary.get("calibration_summary")
        if "exact_mae_evidence" in summary:
            try:
                parsed_evidence = _ExactMaeEvidence.from_payload(summary["exact_mae_evidence"])
            except ValueError as exc:
                trust_errors.append(f"Invalid benchmark_summary.exact_mae_evidence: {exc}")
            else:
                evidence_drifts: list[str] = []
                if mat is not None:
                    evidence_drifts.extend(parsed_evidence.display_drifts(summary, mat))
                for h_name, h_metrics, h_mat in (
                    ("m6", parsed_evidence.m6, m6_mat),
                    ("m12", parsed_evidence.m12, m12_mat),
                ):
                    if h_mat is not None:
                        if h_metrics.count > h_mat:
                            evidence_drifts.append(
                                f"exact_mae_evidence.{h_name}.matched_count ({h_metrics.count}) exceeds {h_name}_mature_count ({h_mat})"
                            )
                        elif isinstance(calibration, dict):
                            cov_key = f"{h_name}_prediction_coverage_ratio"
                            if cov_key in calibration:
                                cal_cov = _is_strict_float(calibration.get(cov_key))
                                expected_cal_cov = round(h_metrics.count / h_mat, 4) if h_mat > 0 else 0.0
                                if cal_cov is None or cal_cov != expected_cal_cov:
                                    evidence_drifts.append(
                                        f"summary.calibration_summary.{cov_key} ({calibration.get(cov_key)!r}) drifts from exact_mae_evidence ({expected_cal_cov!r})"
                                    )
                if evidence_drifts:
                    trust_errors.extend(evidence_drifts)
                else:
                    exact_evidence = parsed_evidence
        elif mat == 0 and m6_mat == 0 and m12_mat == 0:
            no_matches = _ExactMaeMetrics(0, Fraction(0), Fraction(0))
            exact_evidence = _ExactMaeEvidence(no_matches, no_matches, no_matches, Fraction(0), {})

    # 4. Determine governed lineage.
    if dataset_manifest is not None and exp_bench is not None:
        lineage_governed = exp_bench.is_lineage_governed
    else:
        pred_hash_sum = summary.get("prediction_receipt_hash")
        lineage_governed = (
            rec_prov in _ALLOWED_GOVERNED_PROVENANCES
            and summary.get("prediction_source_verified") is True
            and _is_valid_sha256_hex(pred_hash_sum)
        )
        if declared_gate_status == "PASSED":
            pred_hash_art = art_hashes.get("prediction_receipt_hash") if isinstance(art_hashes, dict) else None
            pred_hash_int = integrity.get("prediction_receipt_hash") if isinstance(integrity, dict) else None
            if (
                not _is_valid_sha256_hex(pred_hash_art)
                or pred_hash_art != pred_hash_int
                or pred_hash_art != pred_hash_sum
            ):
                trust_errors.append("prediction_receipt_hash binding mismatch on PASSED receipt")

    if trust_errors or mat is None or match_cnt is None or m6_mat is None or m12_mat is None or bounds_cnt is None or p80_cnt is None:
        return _untrusted_report_evaluation(
            declared_gate_status=declared_gate_status,
            declared_reason_code=declared_reason_code,
            trust_errors=trust_errors or ("Missing required benchmark counts",),
        )

    # 5. Compute exact ratios & evaluate via _evaluate_gate2_thresholds.
    exact_pred_cov = Fraction(match_cnt, mat) if mat > 0 else Fraction(0)
    exact_bounds_cov = Fraction(bounds_cnt, mat) if mat > 0 else Fraction(0)
    exact_p80_cov = Fraction(p80_cnt, mat) if mat > 0 else Fraction(0)

    def _fallback_horizon_pred_cov(h_name: str, h_mat: int) -> Fraction | None:
        if h_mat == 0:
            return Fraction(0)
        cal = summary.get("calibration_summary")
        if not isinstance(cal, dict):
            return None
        cnt = _is_strict_int(cal.get(f"{h_name}_matched_prediction_count"))
        if cnt is None or cnt < 0 or cnt > h_mat:
            return None
        cov_key = f"{h_name}_prediction_coverage_ratio"
        if cov_key in cal:
            cal_cov = _is_strict_float(cal.get(cov_key))
            if cal_cov is None or cal_cov != round(cnt / h_mat, 4):
                return None
        return Fraction(cnt, h_mat)

    if exact_evidence is not None:
        exact_m6_pred_cov = _exact_horizon_pred_cov(exact_evidence.m6, m6_mat)
        exact_m12_pred_cov = _exact_horizon_pred_cov(exact_evidence.m12, m12_mat)
        exact_90d_mae = exact_evidence.matched_90d.normalized_mae_exact
        exact_m6_mae = exact_evidence.m6.normalized_mae_exact
        exact_m12_mae = exact_evidence.m12.normalized_mae_exact
    else:
        exact_m6_pred_cov = _fallback_horizon_pred_cov("m6", m6_mat)
        exact_m12_pred_cov = _fallback_horizon_pred_cov("m12", m12_mat)
        exact_90d_mae = None
        exact_m6_mae = None
        exact_m12_mae = None

    gate2_eval = _evaluate_gate2_thresholds(
        provenance=rec_prov if isinstance(rec_prov, str) else None,
        lineage_governed=lineage_governed,
        mature_label_count=mat,
        m6_mature_count=m6_mat,
        m12_mature_count=m12_mat,
        prediction_coverage_ratio=exact_pred_cov,
        m6_prediction_coverage_ratio=exact_m6_pred_cov,
        m12_prediction_coverage_ratio=exact_m12_pred_cov,
        m6_coverage_ratio=exact_m6_cov,
        m12_coverage_ratio=exact_m12_cov,
        interval_bounds_coverage_ratio=exact_bounds_cov,
        p80_coverage=exact_p80_cov,
        normalized_mae=exact_90d_mae,
        m6_normalized_mae=exact_m6_mae,
        m12_normalized_mae=exact_m12_mae,
        activation_threshold=ACTIVATION_THRESHOLD,
        min_coverage_threshold=MIN_COVERAGE_THRESHOLD,
        max_mae_threshold=MAX_MAE_THRESHOLD,
    )

    def _horizon_pred_cov_verdict(h_mat: int, exact_ratio: Fraction | None, passed: bool) -> Gate2ReportItemVerdict:
        if h_mat == 0:
            return Gate2ReportItemVerdict("UNVERIFIED (NO_MATURE_LABELS)", "N/A (0 mature)", None)
        if exact_ratio is None:
            return Gate2ReportItemVerdict("UNVERIFIED (MISSING_EXACT_EVIDENCE)", "UNVERIFIED", None)
        return Gate2ReportItemVerdict(
            "PASS" if passed else "FAIL",
            _format_exact_cov_observed(exact_ratio, min_cov_exact),
            passed,
        )

    def _horizon_cov_verdict(exact_ratio: Fraction | None, passed: bool) -> Gate2ReportItemVerdict:
        if exact_ratio is None:
            return Gate2ReportItemVerdict("UNVERIFIED (MISSING_EXACT_EVIDENCE)", "UNVERIFIED", None)
        return Gate2ReportItemVerdict(
            "PASS" if passed else "FAIL",
            _format_exact_cov_observed(exact_ratio, min_cov_exact),
            passed,
        )

    def _horizon_mae_verdict(
        h_mat: int,
        h_metrics: _ExactMaeMetrics | None,
        passed: bool,
    ) -> Gate2ReportItemVerdict:
        if h_mat == 0:
            return Gate2ReportItemVerdict("UNVERIFIED (NO_MATURE_LABELS)", "N/A (0 mature)", None)
        if h_metrics is None:
            return Gate2ReportItemVerdict("UNVERIFIED (MISSING_EXACT_EVIDENCE)", "UNVERIFIED", None)
        if h_metrics.count == 0:
            return Gate2ReportItemVerdict("UNVERIFIED (NO_MATCHED_PREDICTIONS)", "N/A (0 matched)", None)
        return Gate2ReportItemVerdict(
            "PASS" if passed else "FAIL",
            _format_exact_mae_observed(h_metrics.normalized_mae_exact, max_mae_exact),
            passed,
        )

    mae_90d_verdict = _horizon_mae_verdict(
        mat,
        exact_evidence.matched_90d if exact_evidence is not None else None,
        gate2_eval.mae_90d_passed,
    )
    m6_mae_verdict = _horizon_mae_verdict(
        m6_mat,
        exact_evidence.m6 if exact_evidence is not None else None,
        gate2_eval.m6_mae_passed,
    )
    m12_mae_verdict = _horizon_mae_verdict(
        m12_mat,
        exact_evidence.m12 if exact_evidence is not None else None,
        gate2_eval.m12_mae_passed,
    )

    def _short_tag(v: Gate2ReportItemVerdict) -> str:
        if v.passed is True:
            return "PASS"
        if v.passed is False:
            return "FAIL"
        return "UNVERIFIED"

    mae_items = (mae_90d_verdict, m6_mae_verdict, m12_mae_verdict)
    mae_summary_obs = f"90d={_short_tag(mae_90d_verdict)}, M6={_short_tag(m6_mae_verdict)}, M12={_short_tag(m12_mae_verdict)}"
    if any(v.passed is False for v in mae_items):
        mae_summary_verdict = Gate2ReportItemVerdict("FAIL (GOVERNED_DISABLED)", mae_summary_obs, False)
    elif all(v.passed is True for v in mae_items):
        mae_summary_verdict = Gate2ReportItemVerdict("PASS", mae_summary_obs, True)
    else:
        priority = (
            "UNVERIFIED (UNTRUSTED_EVIDENCE)",
            "UNVERIFIED (MISSING_EXACT_EVIDENCE)",
            "UNVERIFIED (NO_MATURE_LABELS)",
            "UNVERIFIED (NO_MATCHED_PREDICTIONS)",
        )
        chosen = next((s for s in priority if any(v.status == s for v in mae_items)), "UNVERIFIED (MISSING_EXACT_EVIDENCE)")
        mae_summary_verdict = Gate2ReportItemVerdict(chosen, mae_summary_obs, None)

    # 6. Overall verdict reconciliation against declared receipt fields.
    non_mae_passed = (
        lineage_governed
        and gate2_eval.labels_sufficient
        and gate2_eval.coverage_passed
        and gate2_eval.bounds_cov_passed
    )
    effective_passed = gate2_eval.gate2_passed and (exact_evidence is not None) and (mae_summary_verdict.passed is True)
    effective_gate_status = "PASSED" if effective_passed else "REJECTED_GOVERNED_DISABLED"
    effective_is_governed_disabled = not effective_passed
    effective_handback_required = not effective_passed
    if exact_evidence is None and non_mae_passed:
        effective_reason_code = "INSUFFICIENT_EXACT_EVIDENCE"
    else:
        effective_reason_code = gate2_eval.reason_code

    verdict_errors: list[str] = []
    if declared_gate_status != effective_gate_status:
        verdict_errors.append(
            f"gate_status mismatch: declared {declared_gate_status!r}, re-derived {effective_gate_status!r}"
        )
    if receipt.get("is_governed_disabled") is not effective_is_governed_disabled:
        verdict_errors.append(
            f"is_governed_disabled mismatch: declared {receipt.get('is_governed_disabled')!r}, re-derived {effective_is_governed_disabled!r}"
        )
    if summary.get("is_gate2_passed") is not effective_passed:
        verdict_errors.append(
            f"is_gate2_passed mismatch: declared {summary.get('is_gate2_passed')!r}, re-derived {effective_passed!r}"
        )
    expected_sum_status = "ACTIVE" if effective_passed else "GOVERNED_DISABLED"
    if summary.get("status") != expected_sum_status:
        verdict_errors.append(
            f"summary.status mismatch: declared {summary.get('status')!r}, re-derived {expected_sum_status!r}"
        )
    if summary.get("reason_code") != effective_reason_code:
        verdict_errors.append(
            f"summary.reason_code mismatch: declared {summary.get('reason_code')!r}, re-derived {effective_reason_code!r}"
        )
    if declared_reason_code != effective_reason_code:
        verdict_errors.append(
            f"handback.reason_code mismatch: declared {declared_reason_code!r}, re-derived {effective_reason_code!r}"
        )

    return Gate2ReportEvaluation(
        effective_gate_status=effective_gate_status,
        effective_is_governed_disabled=effective_is_governed_disabled,
        effective_handback_required=effective_handback_required,
        effective_reason_code=effective_reason_code,
        declared_gate_status=declared_gate_status,
        declared_reason_code=declared_reason_code,
        is_evidence_trusted=not verdict_errors,
        trust_errors=tuple(verdict_errors),
        mature_labels=Gate2ReportItemVerdict(
            "PASS" if gate2_eval.labels_sufficient else "FAIL (GOVERNED_DISABLED)",
            str(mat),
            gate2_eval.labels_sufficient,
        ),
        matched_predictions=Gate2ReportItemVerdict("INFO", str(match_cnt), None),
        prediction_coverage_90d=Gate2ReportItemVerdict(
            "PASS" if gate2_eval.pred_90d_passed else "FAIL",
            _format_exact_cov_observed(exact_pred_cov, min_cov_exact),
            gate2_eval.pred_90d_passed,
        ),
        m6_prediction_coverage=_horizon_pred_cov_verdict(m6_mat, exact_m6_pred_cov, gate2_eval.m6_pred_cov_passed),
        m12_prediction_coverage=_horizon_pred_cov_verdict(m12_mat, exact_m12_pred_cov, gate2_eval.m12_pred_cov_passed),
        interval_bounds_coverage=Gate2ReportItemVerdict(
            "PASS" if gate2_eval.bounds_cov_passed else "FAIL",
            _format_exact_cov_observed(exact_bounds_cov, min_cov_exact),
            gate2_eval.bounds_cov_passed,
        ),
        m6_horizon_coverage=_horizon_cov_verdict(exact_m6_cov, gate2_eval.m6_cov_passed),
        m12_horizon_coverage=_horizon_cov_verdict(exact_m12_cov, gate2_eval.m12_cov_passed),
        p80_coverage=Gate2ReportItemVerdict(
            "PASS" if gate2_eval.p80_cov_passed else "FAIL",
            _format_exact_cov_observed(exact_p80_cov, min_cov_exact),
            gate2_eval.p80_cov_passed,
        ),
        normalized_mae_90d=mae_90d_verdict,
        m6_normalized_mae=m6_mae_verdict,
        m12_normalized_mae=m12_mae_verdict,
        normalized_mae_summary=mae_summary_verdict,
    )


__all__ = [
    "ACTIVATION_THRESHOLD",
    "MIN_COVERAGE_THRESHOLD",
    "MAX_MAE_THRESHOLD",
    "GATE2_RECEIPT_SCHEMA_VERSION",
    "GATE2_RECEIPT_KIND",
    "CANONICAL_CANDIDATE_SITE_VIEW_COLUMNS",
    "CANONICAL_DISCOVERY_INVENTORY_SQL",
    "build_discovery_inventory_sql",
    "SiteScoreOpeningOutcomeBenchmarkResult",
    "Gate2ReceiptVerificationResult",
    "Gate2ReportItemVerdict",
    "Gate2ReportEvaluation",
    "normalize_candidate_site_inventory_row",
    "evaluate_sitescore_opening_outcome_benchmark",
    "evaluate_sitescore_gate2_receipt_for_report",
    "build_sitescore_opening_outcome_model_card",
    "build_sitescore_gate2_receipt",
    "verify_sitescore_gate2_receipt",
    "compute_gate2_receipt_sha256",
    "compute_handback_sha256",
    "compute_model_card_sha256",
]
