from __future__ import annotations

import math
import numbers
from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction


def calculate_mape(actuals: list[float], predictions: list[float]) -> float:
    """Calculate Mean Absolute Percentage Error (MAPE)."""
    valid_count = 0
    total_abs_pct_error = 0.0
    for act, pred in zip(actuals, predictions, strict=False):
        if abs(act) > 1e-9:
            total_abs_pct_error += abs((act - pred) / act)
            valid_count += 1
    return total_abs_pct_error / valid_count if valid_count > 0 else 0.0

def calculate_rmse(actuals: list[float], predictions: list[float]) -> float:
    """Calculate Root Mean Squared Error (RMSE)."""
    n = len(actuals)
    if n == 0:
        return 0.0
    mse = sum((act - pred) ** 2 for act, pred in zip(actuals, predictions, strict=False)) / n
    return math.sqrt(mse)

def calculate_mae(actuals: list[float], predictions: list[float]) -> float:
    """Calculate Mean Absolute Error (MAE)."""
    n = len(actuals)
    if n == 0:
        return 0.0
    return sum(abs(act - pred) for act, pred in zip(actuals, predictions, strict=False)) / n

def run_rolling_backtest(
    model_predict_fn: Callable[[list[float], int], list[float]],
    series: list[float],
    horizons: list[int],
    min_train_size: int,
    step_size: int = 1,
) -> dict[int, dict[str, float]]:
    """Execute rolling-origin backtesting over a single time series.
    
    Args:
        model_predict_fn: A function that takes (history: list[float], horizon: int) 
                         and returns a list of H predictions.
        series: The full historical time series of float values.
        horizons: List of horizons (e.g. [4, 8, 12, 24]) to calculate metrics for.
        min_train_size: The minimum size of the history to start making predictions.
        step_size: How many steps to roll forward the origin.
        
    Returns:
        A dictionary mapping horizon (int) to a metrics dict containing 'mape', 'rmse', 'mae'.
    """
    if not series or not horizons:
        return {}
        
    max_h = max(horizons)
    n_points = len(series)
    
    # Store predictions and actuals per horizon
    # Key: horizon, Value: (actuals, predictions)
    horizon_data: dict[int, tuple[list[float], list[float]]] = {
        h: ([], []) for h in horizons
    }
    
    # Rolling origin loop
    # The origin is the last index of the available training data
    origin = min_train_size
    while origin + max_h <= n_points:
        history = series[:origin]
        
        # Predict up to max horizon
        predictions = model_predict_fn(history, max_h)
        
        # Collect predictions for each horizon
        for h in horizons:
            pred_val = predictions[h - 1]
            act_val = series[origin + h - 1]
            horizon_data[h][0].append(act_val)
            horizon_data[h][1].append(pred_val)
            
        origin += step_size
        
    # Calculate metrics for each horizon
    results = {}
    for h in horizons:
        actuals, predictions = horizon_data[h]
        if not actuals:
            continue
            
        results[h] = {
            "mape": round(calculate_mape(actuals, predictions), 6),
            "rmse": round(calculate_rmse(actuals, predictions), 6),
            "mae": round(calculate_mae(actuals, predictions), 6),
        }
        
    return results


from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from shared.governance.decision_policy import DecisionPolicy

from models.shared_ml.validation import (
    MetricThreshold,
    ValidationRuleFailure,
    ValidationStatus,
    effective_thresholds,
)


@dataclass(frozen=True)
class BacktestReceipt:
    """Auditable, immutable receipt of a model candidate backtest evaluation.

    Binds the model version, dataset snapshot, code version (git SHA), and
    governing DecisionPolicy version. Required for FULL and CANARY release admission.
    """

    receipt_id: str
    model_name: str
    model_version: str
    dataset_snapshot_id: str
    code_version: str
    decision_policy_version_id: str
    status: ValidationStatus = ValidationStatus.PASSED
    metrics: Mapping[str, float] = field(default_factory=dict)
    baseline_metrics: Mapping[str, float] = field(default_factory=dict)
    thresholds: Sequence[MetricThreshold] = ()
    failed_rules: Sequence[ValidationRuleFailure] = ()
    horizon_metrics: Mapping[str | int, Mapping[str, float]] = field(default_factory=dict)
    calibration_summary: Mapping[str, Any] = field(default_factory=dict)
    requested_by: str = "system"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    audit_event_id: str | None = None
    report_artifact_uri: str | None = None
    report_sha256: str | None = None

    def __post_init__(self) -> None:
        required = {
            "receipt_id": self.receipt_id,
            "model_name": self.model_name,
            "model_version": self.model_version,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "code_version": self.code_version,
            "decision_policy_version_id": self.decision_policy_version_id,
        }
        missing = [k for k, v in required.items() if not str(v or "").strip()]
        if missing:
            raise ValueError(f"backtest receipt requires {', '.join(missing)}")
        object.__setattr__(self, "metrics", _clone_backtest_value(self.metrics))
        object.__setattr__(self, "baseline_metrics", _clone_backtest_value(self.baseline_metrics))
        if isinstance(self.thresholds, Sequence) and not isinstance(self.thresholds, (str, bytes)):
            object.__setattr__(self, "thresholds", tuple(self.thresholds))
        if isinstance(self.failed_rules, Sequence) and not isinstance(self.failed_rules, (str, bytes)):
            object.__setattr__(self, "failed_rules", tuple(self.failed_rules))
        object.__setattr__(self, "horizon_metrics", _clone_backtest_value(self.horizon_metrics))
        object.__setattr__(self, "calibration_summary", _clone_backtest_value(self.calibration_summary))
        horizon_failures = _collect_horizon_metric_failures(self.horizon_metrics)
        if horizon_failures:
            existing = tuple(self.failed_rules)
            merged = existing + tuple(f for f in horizon_failures if f not in existing)
            object.__setattr__(self, "status", ValidationStatus.FAILED)
            object.__setattr__(self, "failed_rules", merged)

    @property
    def passed(self) -> bool:
        return self.status is ValidationStatus.PASSED

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "receipt_id": self.receipt_id,
            "model_name": self.model_name,
            "model_version": self.model_version,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "code_version": self.code_version,
            "decision_policy_version_id": self.decision_policy_version_id,
            "status": self.status.value if hasattr(self.status, "value") else str(self.status),
            "passed": self.passed,
            "metrics": dict(self.metrics),
            "baseline_metrics": dict(self.baseline_metrics),
            "thresholds": [
                threshold.to_dict() if hasattr(threshold, "to_dict") else threshold
                for threshold in self.thresholds
            ],
            "failed_rules": [
                failure.to_dict() if hasattr(failure, "to_dict") else failure
                for failure in self.failed_rules
            ],
            "horizon_metrics": _serialize_horizon_metrics(self.horizon_metrics),
            "calibration_summary": dict(self.calibration_summary),
            "requested_by": self.requested_by,
            "created_at": self.created_at.isoformat(),
        }
        if self.audit_event_id is not None:
            data["audit_event_id"] = self.audit_event_id
        if self.report_artifact_uri is not None:
            data["report_artifact_uri"] = self.report_artifact_uri
        if self.report_sha256 is not None:
            data["report_sha256"] = self.report_sha256
        # Evaluation uses the original inputs; only the audit/API representation
        # replaces non-finite floats with JSON null. failed_rules retains the reason,
        # and finite values (including zero) are never changed.
        return _backtest_json_value(data)


def _clone_backtest_value(value: Any) -> Any:
    """Deep-clone mutable containers with pickle-safe builtins to isolate receipts."""
    if isinstance(value, Mapping):
        return {key: _clone_backtest_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone_backtest_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_clone_backtest_value(item) for item in value)
    if isinstance(value, set):
        return {_clone_backtest_value(item) for item in value}
    return value


def _is_bool_value(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    return type(value).__module__ == "numpy" and type(value).__name__ in {"bool", "bool_"}


def _backtest_json_key(key: Any) -> Any:
    if isinstance(key, str):
        return key
    if _is_bool_value(key):
        return bool(key)
    if isinstance(key, numbers.Integral):
        return int(key)
    if isinstance(key, (numbers.Real, Decimal)):
        try:
            numeric = float(key)
        except (OverflowError, TypeError, ValueError):
            return str(key)
        return numeric if math.isfinite(numeric) else str(key)
    if key is None:
        return None
    return str(key)


def _backtest_json_value(value: Any) -> Any:
    if _is_bool_value(value):
        return bool(value)
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, (numbers.Real, Decimal)):
        try:
            numeric = float(value)
        except (OverflowError, TypeError, ValueError):
            return None
        return numeric if math.isfinite(numeric) else None
    if isinstance(value, numbers.Complex):
        return str(value)
    if isinstance(value, Mapping):
        return {
            _backtest_json_key(key): _backtest_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_backtest_json_value(item) for item in value]
    return value


def _coerce_finite_float(value: Any) -> float | None:
    if value is None or _is_bool_value(value):
        return None
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _canonical_horizon_key(raw_key: Any) -> tuple[str | None, str | None]:
    if _is_bool_value(raw_key):
        return None, f"horizon key {raw_key!r} is not a valid horizon identifier"
    if isinstance(raw_key, numbers.Integral):
        return str(int(raw_key)), None
    if isinstance(raw_key, str):
        canonical = raw_key.strip()
        if not canonical:
            return None, f"horizon key {raw_key!r} must not be empty"
        return canonical, None
    return None, f"horizon key {raw_key!r} is not a valid horizon identifier"


def _collect_horizon_metric_failures(
    horizon_metrics: Any,
) -> tuple[ValidationRuleFailure, ...]:
    """Validate optional per-horizon metrics for finite values and canonical key uniqueness."""
    if horizon_metrics is None:
        return ()
    if not isinstance(horizon_metrics, Mapping):
        return (
            ValidationRuleFailure(
                rule_name="backtest:horizon_metrics",
                severity=ValidationStatus.FAILED,
                message="backtest horizon_metrics must be a mapping",
            ),
        )
    if not horizon_metrics:
        return ()

    failures: list[ValidationRuleFailure] = []
    seen_by_canonical: dict[str, list[Any]] = {}

    for raw_key, metric_map in horizon_metrics.items():
        canonical, key_error = _canonical_horizon_key(raw_key)
        if key_error is not None:
            failures.append(
                ValidationRuleFailure(
                    rule_name="backtest:horizon_metrics",
                    severity=ValidationStatus.FAILED,
                    message=f"backtest {key_error}",
                )
            )
            horizon_label = repr(raw_key)
        else:
            seen_by_canonical.setdefault(canonical, []).append(raw_key)
            horizon_label = canonical

        if not isinstance(metric_map, Mapping):
            failures.append(
                ValidationRuleFailure(
                    rule_name=f"backtest:horizon:{horizon_label}",
                    severity=ValidationStatus.FAILED,
                    message=f"backtest horizon {horizon_label} metrics must be a mapping",
                )
            )
            continue

        for metric_name, raw_value in metric_map.items():
            if not isinstance(metric_name, str) or not metric_name.strip():
                failures.append(
                    ValidationRuleFailure(
                        rule_name=f"backtest:horizon:{horizon_label}",
                        severity=ValidationStatus.FAILED,
                        message=(
                            f"backtest horizon {horizon_label} metric name "
                            f"{metric_name!r} must be a non-empty string"
                        ),
                    )
                )
                continue
            if _coerce_finite_float(raw_value) is None:
                failures.append(
                    ValidationRuleFailure(
                        rule_name=f"backtest:horizon:{horizon_label}:{metric_name}",
                        severity=ValidationStatus.FAILED,
                        message=(
                            f"backtest horizon {horizon_label} metric {metric_name} "
                            "is not a finite numeric value"
                        ),
                    )
                )

    for canonical, raw_keys in seen_by_canonical.items():
        if len(raw_keys) > 1:
            raw_desc = ", ".join(f"{k!r} ({type(k).__name__})" for k in raw_keys)
            failures.append(
                ValidationRuleFailure(
                    rule_name=f"backtest:horizon:{canonical}",
                    severity=ValidationStatus.FAILED,
                    message=(
                        f"backtest horizon_metrics has colliding keys for horizon "
                        f"{canonical!r}: {raw_desc}"
                    ),
                )
            )

    return tuple(failures)


def _allocate_unique_horizon_key(
    candidate: str,
    *,
    reserved_keys: set[str],
    used_keys: set[str],
) -> str:
    if candidate not in reserved_keys and candidate not in used_keys:
        return candidate
    suffix = 1
    while True:
        suffixed = f"{candidate}#{suffix}"
        if suffixed not in reserved_keys and suffixed not in used_keys:
            return suffixed
        suffix += 1


def _serialize_horizon_metrics(horizon_metrics: Any) -> Any:
    """Serialize horizon_metrics safely for audit/API without silently overwriting colliding keys."""
    if not isinstance(horizon_metrics, Mapping):
        return _backtest_json_value(horizon_metrics)

    entries: list[tuple[Any, str, Any]] = []
    counts: dict[str, int] = {}
    for raw_key, raw_metrics in horizon_metrics.items():
        canonical, _ = _canonical_horizon_key(raw_key)
        base_key = canonical if canonical is not None else str(raw_key)
        counts[base_key] = counts.get(base_key, 0) + 1
        entries.append((raw_key, base_key, raw_metrics))

    reserved_keys = set(counts)
    serialized: dict[str, Any] = {}
    used_keys: set[str] = set()
    for raw_key, base_key, raw_metrics in entries:
        if counts[base_key] == 1:
            out_key = base_key
        else:
            candidate = f"{base_key} ({type(raw_key).__name__}:{raw_key!r})"
            out_key = _allocate_unique_horizon_key(
                candidate,
                reserved_keys=reserved_keys,
                used_keys=used_keys,
            )
        used_keys.add(out_key)
        value = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else raw_metrics
        serialized[out_key] = _backtest_json_value(value)
    return serialized


def _exact_real(value: Any) -> Any:
    """Lower a real number to a builtin or Fraction holding exactly the same value.

    Python compares int, float, Decimal and Fraction exactly. NumPy scalars round
    the other operand to their own precision first, so ``np.float32(0.1)`` would
    equal ``0.100000004``.
    """
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, (Decimal, Fraction)):
        return value
    try:
        return Fraction(*value.as_integer_ratio())
    except OverflowError:
        return math.inf if value > 0 else -math.inf
    except ValueError:
        return math.nan


def _same_number(left: Any, right: Any) -> bool:
    if not all(isinstance(value, (numbers.Real, Decimal)) for value in (left, right)):
        return _same_number(left.real, right.real) and _same_number(left.imag, right.imag)
    left, right = _exact_real(left), _exact_real(right)
    left_nan, right_nan = (
        value.is_nan() if isinstance(value, Decimal) else value != value
        for value in (left, right)
    )
    if left_nan or right_nan:
        return left_nan and right_nan
    return left == right


def _same_backtest_value(left: Any, right: Any) -> bool:
    # Horizon and gate rules reject booleans, so True is not the evidence 1.0.
    if _is_bool_value(left) or _is_bool_value(right):
        return _is_bool_value(left) and _is_bool_value(right) and bool(left) == bool(right)
    if isinstance(left, numbers.Number) and isinstance(right, numbers.Number):
        return _same_number(left, right)
    if is_dataclass(left) and not isinstance(left, type):
        return type(left) is type(right) and all(
            _same_backtest_value(getattr(left, f.name), getattr(right, f.name))
            for f in fields(left)
        )
    if isinstance(left, Mapping):
        return (
            isinstance(right, Mapping)
            and left.keys() == right.keys()
            and all(_same_backtest_value(left[key], right[key]) for key in left)
        )
    if isinstance(left, (list, tuple)):
        return (
            type(left) is type(right)
            and len(left) == len(right)
            and all(_same_backtest_value(a, b) for a, b in zip(left, right, strict=True))
        )
    return bool(left == right)


def backtest_receipts_match(left: BacktestReceipt, right: BacktestReceipt) -> bool:
    """Compare stored receipt evidence without the lossy JSON form.

    ``to_dict`` maps NaN and infinities to ``None`` for strict JSON audit, so it
    cannot tell a NaN replay from an infinity rewrite. Durable readback also
    yields a fresh NaN object, which breaks dataclass equality. Compare the raw
    values instead: NaN matches only NaN, numbers match only at the same exact
    value whatever their type, and every other value keeps ``==``.
    """
    return _same_backtest_value(left, right)


def enforce_backtest_receipt_horizon_rules(receipt: BacktestReceipt) -> BacktestReceipt:
    """Apply shared horizon_metrics validation rules to a BacktestReceipt."""
    horizon_failures = _collect_horizon_metric_failures(receipt.horizon_metrics)
    if not horizon_failures:
        return receipt
    existing = tuple(receipt.failed_rules)
    merged = existing + tuple(f for f in horizon_failures if f not in existing)
    if receipt.status is ValidationStatus.FAILED and merged == existing:
        return receipt
    return replace(receipt, status=ValidationStatus.FAILED, failed_rules=merged)


def _evaluate_backtest_threshold(
    threshold: MetricThreshold,
    *,
    metrics: Mapping[str, float],
    baseline: Mapping[str, float],
) -> tuple[ValidationStatus, str | None]:
    name = threshold.metric_name
    if name not in metrics or metrics[name] is None:
        return (
            ValidationStatus.FAILED,
            f"backtest metric {name} missing from evaluation inputs",
        )
    metric_val = _coerce_finite_float(metrics[name])
    if metric_val is None:
        return (
            ValidationStatus.FAILED,
            f"backtest metric {name} is not a finite numeric value",
        )

    baseline_present = name in baseline and baseline[name] is not None
    baseline_val = _coerce_finite_float(baseline[name]) if baseline_present else None

    status, message = threshold.evaluate(
        metric_val,
        baseline_value=baseline_val,
    )
    if status is ValidationStatus.FAILED:
        return status, message

    needs_hard_baseline = (
        threshold.max_degradation is not None
        or threshold.max_relative_degradation is not None
    )
    if needs_hard_baseline:
        if not baseline_present:
            return (
                ValidationStatus.FAILED,
                f"backtest metric {name} missing required baseline metric for degradation comparison",
            )
        if baseline_val is None:
            return (
                ValidationStatus.FAILED,
                f"backtest metric {name} baseline metric is not a finite numeric value for degradation comparison",
            )
    if threshold.max_relative_degradation is not None and baseline_val == 0.0:
        return (
            ValidationStatus.FAILED,
            f"backtest metric {name} baseline metric is zero; cannot evaluate relative degradation",
        )

    if status is ValidationStatus.WARNING:
        return status, message

    needs_warning_baseline = (
        threshold.warning_max_degradation is not None
        or threshold.warning_max_relative_degradation is not None
    )
    if needs_warning_baseline:
        if not baseline_present:
            return (
                ValidationStatus.WARNING,
                f"backtest metric {name} missing baseline metric for warning degradation comparison",
            )
        if baseline_val is None:
            return (
                ValidationStatus.WARNING,
                f"backtest metric {name} baseline metric is not a finite numeric value for warning degradation comparison",
            )
    if threshold.warning_max_relative_degradation is not None and baseline_val == 0.0:
        return (
            ValidationStatus.WARNING,
            f"backtest metric {name} baseline metric is zero; cannot evaluate warning relative degradation",
        )

    return ValidationStatus.PASSED, None


def evaluate_backtest_run(
    *,
    model_name: str,
    model_version: str,
    dataset_snapshot_id: str,
    code_version: str,
    metrics: Mapping[str, float],
    baseline_metrics: Mapping[str, float] | None = None,
    thresholds: Sequence[MetricThreshold] = (),
    decision_policy: DecisionPolicy | None = None,
    horizon_metrics: Mapping[str | int, Mapping[str, float]] | None = None,
    calibration_summary: Mapping[str, Any] | None = None,
    requested_by: str = "system",
    receipt_id: str | None = None,
    report_artifact_uri: str | None = None,
    report_sha256: str | None = None,
) -> BacktestReceipt:
    effective = effective_thresholds(
        thresholds,
        decision_policy,
        model_name=model_name,
    )
    baseline = dict(baseline_metrics or {})
    failures: list[ValidationRuleFailure] = []
    worst_status = ValidationStatus.PASSED

    for threshold in effective:
        status, message = _evaluate_backtest_threshold(
            threshold,
            metrics=metrics,
            baseline=baseline,
        )
        if status is ValidationStatus.PASSED:
            continue
        failures.append(
            ValidationRuleFailure(
                rule_name=f"backtest:{threshold.metric_name}",
                severity=status,
                message=message or f"backtest metric {threshold.metric_name} threshold breached",
            )
        )
        if status is ValidationStatus.FAILED:
            worst_status = ValidationStatus.FAILED
        elif worst_status is ValidationStatus.PASSED:
            worst_status = ValidationStatus.WARNING

    horizon_failures = _collect_horizon_metric_failures(horizon_metrics)
    if horizon_failures:
        failures.extend(horizon_failures)
        worst_status = ValidationStatus.FAILED

    policy_version_id = decision_policy.policy_version_id if decision_policy else None
    if not policy_version_id:
        raise ValueError("backtest evaluation requires a governing DecisionPolicy")

    return BacktestReceipt(
        receipt_id=receipt_id or f"backtest-{uuid4()}",
        model_name=model_name,
        model_version=model_version,
        dataset_snapshot_id=dataset_snapshot_id,
        code_version=code_version,
        decision_policy_version_id=policy_version_id,
        status=worst_status,
        metrics=_clone_backtest_value(metrics),
        baseline_metrics=_clone_backtest_value(baseline),
        thresholds=tuple(effective),
        failed_rules=tuple(failures),
        horizon_metrics=_clone_backtest_value(horizon_metrics) if horizon_metrics is not None else {},
        calibration_summary=_clone_backtest_value(calibration_summary) if calibration_summary is not None else {},
        requested_by=requested_by,
        report_artifact_uri=report_artifact_uri,
        report_sha256=report_sha256,
    )


__all__ = [
    "BacktestReceipt",
    "backtest_receipts_match",
    "calculate_mae",
    "calculate_mape",
    "calculate_rmse",
    "enforce_backtest_receipt_horizon_rules",
    "evaluate_backtest_run",
    "run_rolling_backtest",
]
