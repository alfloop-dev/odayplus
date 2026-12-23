"""Read the saved forecast for one already authorized Store Ops alert issue.

This projection does not execute a model, resolve today's model alias or policy,
choose the latest forecast, or save copied predictions into workflow state.
Model metadata is recorded execution evidence, not a new artifact verification.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from modules.forecastops.domain.forecasting import (
    FORECAST_RECOMMENDED_ACTIONS,
    OBSERVED_WINDOW_VALUE_KIND,
    Alert,
    ForecastBand,
    ForecastOutput,
    InterventionHandoff,
    OperationalDimension,
    TurningPointOutput,
    _stable_id,
    forecast_output_identity,
    prediction_identity,
    resolve_operational_dimension,
)
from modules.forecastops.domain.root_cause import CAUSE_CATEGORIES, RootCauseAssessment
from modules.opsboard.application.store_ops import StoreOpsLiveDataUnavailable
from modules.opsboard.audit.application.evidence_artifact import (
    EvidenceArtifact,
    EvidenceArtifactUnavailable,
    _csv_bytes,
)
from modules.opsboard.audit.application.evidence_general_formats import _pdf
from modules.opsboard.audit.application.report_provenance import classify_report_provenance
from shared.domain.models import ForecastOutput as CanonicalForecastOutput
from shared.domain.models import Prediction, PredictionRun
from shared.infrastructure.persistence.repositories import DurableForecastOpsRepository

_WEEKS = (4, 8, 12, 24)
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _aware(value: Any) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _band(value: Any) -> bool:
    return (
        isinstance(value, ForecastBand)
        and all(_finite(item) for item in (value.p10, value.p50, value.p90))
        and value.p10 <= value.p50 <= value.p90
    )


def _binding(output: ForecastOutput) -> dict[str, Any] | None:
    metadata = output.model_metadata
    if (
        not isinstance(metadata, dict)
        or metadata.get("model_service") != "forecastops"
        or metadata.get("model_id") != output.model_version
        or metadata.get("model_name") != output.model_name
        or metadata.get("model_engine") != output.engine_name
        or not _text(output.engine_name)
        or output.engine_name == "baseline"
        or not all(_text(metadata.get(key)) for key in (
            "model_id", "model_name", "model_version", "model_stage",
            "dataset_snapshot_id", "feature_schema_version", "label_version",
        ))
        or not isinstance(metadata.get("artifact_sha256"), str)
        or _SHA256.fullmatch(metadata["artifact_sha256"]) is None
        or type(metadata.get("prediction_count")) is not int
        or metadata["prediction_count"] != len(_WEEKS)
        or any(metadata.get(key) is not None and not _text(metadata[key]) for key in (
            "registry_version", "source_run_id", "mlflow_run_id", "model_approved_by",
            "model_approved_at", "binding_resolved_at",
        ))
    ):
        return None
    # Explicit public execution fields only; never expose an artifact URI,
    # nested estimator payload, credentials or caller-supplied metadata blob.
    return {key: metadata.get(key) for key in (
        "model_service", "model_id", "model_name", "model_version", "model_stage",
        "dataset_snapshot_id", "feature_schema_version", "label_version",
        "artifact_sha256", "model_engine", "registry_version", "source_run_id",
        "mlflow_run_id", "model_approved_by", "model_approved_at", "binding_resolved_at",
    )}


def _is_event_dimension_output(output: ForecastOutput) -> bool:
    metadata = output.model_metadata
    return (
        output.target_metric != OperationalDimension.REVENUE.value
        and output.engine_name == "operational_event_producer"
        and isinstance(metadata, dict)
        and metadata.get("producer_kind") == "operational_event_rule"
        and metadata.get("dimension") == output.target_metric
        and metadata.get("model_trained") is False
        and isinstance(output.source_event_ids, tuple)
        and len(output.source_event_ids) > 0
        and all(_text(event_id) for event_id in output.source_event_ids)
    )


def _producer_binding(output: ForecastOutput) -> dict[str, Any] | None:
    if not _is_event_dimension_output(output):
        return None
    return {
        "producerKind": "operational_event_rule",
        "engine": output.engine_name,
        "producerName": output.model_name,
        "producerVersion": output.model_version,
        "modelTrained": False,
        "dataProvenance": output.data_provenance or "SIMULATED",
        "sourceEventIds": list(output.source_event_ids),
        "calculationDetails": dict(output.calculation_details),
    }


# The event word comes from the job request body and nothing on the server
# verifies it, so REAL is a claim and never classifies data as observed.
_UNVERIFIED_REAL = "REAL"


def _source_classification(
    recorded: str | None, source_snapshot_ids: list[str], dataset_snapshot_id: str | None,
) -> dict[str, Any]:
    """The one source classification the screen, API and every report format share."""
    claimed_real = recorded == _UNVERIFIED_REAL
    if recorded is None or claimed_real:
        record = None
    else:
        record = {"businessData": "SIMULATED" if recorded == "SIMULATED" else "unknown"}
    return classify_report_provenance(
        source_snapshot_ids=source_snapshot_ids,
        dataset_snapshot_id=dataset_snapshot_id,
        recorded_provenance=record,
        unverified_observed_claim=claimed_real,
        unrecorded_reason_code="FORECAST_SOURCE_DATA_PROVENANCE_UNCLASSIFIED"
        if record is not None and recorded != "SIMULATED"
        else "FORECAST_SOURCE_DATA_PROVENANCE_NOT_RECORDED",
    )


def _matches_alert(alert: Alert, output: ForecastOutput) -> bool:
    evidence = alert.evidence_json
    if not isinstance(evidence, dict):
        return False
    if "target_metric" in evidence and evidence.get("target_metric") not in {None, ""}:
        if evidence.get("target_metric") != output.target_metric:
            return False
    if "operational_dimension" in evidence and evidence.get("operational_dimension") not in {None, ""}:
        if evidence.get("operational_dimension") != output.target_metric:
            return False
    if output.source_event_ids and evidence.get("source_event_ids") != list(output.source_event_ids):
        return False
    return (
        evidence.get("policy_id") == alert.policy_id
        and evidence.get("policy_version") == alert.policy_version
        and evidence.get("policy_version_id") == alert.policy_version_id
        and all(evidence.get(key) == getattr(output, field) for key, field in (
            ("actual_revenue", "actual_revenue"), ("forecast_p50", "p50"),
            ("sitescore_baseline_p50", "sitescore_baseline_p50"),
            ("sitescore_gap_ratio", "sitescore_gap_ratio"),
            ("trajectory_class", "trajectory_class"), ("engine_name", "engine_name"),
            ("model_name", "model_name"), ("model_version", "model_version"),
        ))
    )


def _joined_output(
    output: ForecastOutput,
    canonical: Any,
    run: Any,
    predictions: Any,
    *,
    run_model_versions: set[str] | None = None,
) -> bool:
    spec = resolve_operational_dimension(output.target_metric)
    if spec is None or spec.dimension.value != output.target_metric:
        return False
    bands = [getattr(output, f"w{weeks}") for weeks in _WEEKS]
    is_event_dim = _is_event_dimension_output(output)
    run_model_matches = isinstance(run, PredictionRun) and (
        run.model_version_id == output.model_version
        or (
            is_event_dim
            and run_model_versions is not None
            and run.model_version_id in run_model_versions
        )
    )
    if (
        type(output.horizon_days) is not int
        or output.horizon_days not in tuple(weeks * 7 for weeks in _WEEKS)
        or not all(_band(item) for item in bands)
        or not all(_finite(getattr(output, key)) for key in (
            "p10", "p50", "p90", "actual_revenue", "sitescore_gap_ratio",
        ))
        or not _turning_points_bound(output)
        or output.sitescore_baseline_p50 is not None and not _finite(output.sitescore_baseline_p50)
        or not all(_aware(value) for value in (output.prediction_origin_time, output.scored_at))
        or type(output.forecast_version) is not int or output.forecast_version < 1
        or not _text(output.feature_version) or not _text(output.policy_version)
        or not isinstance(output.source_snapshot_ids, tuple) or not output.source_snapshot_ids
        or not all(_text(value) for value in output.source_snapshot_ids)
        or output.data_quality_score is not None and not _finite(output.data_quality_score)
        or output.data_staleness_days is not None and (
            type(output.data_staleness_days) is not int or output.data_staleness_days < 0
        )
        or not isinstance(canonical, CanonicalForecastOutput)
        or not all(getattr(canonical, key) == getattr(output, key) for key in (
            "forecast_output_id", "store_id", "prediction_run_id", "horizon_days",
            "target_metric", "p10", "p50", "p90", "trajectory_class", "sitescore_gap_ratio",
        ))
        or canonical.turning_point_heuristic_index != output.turning_point_index.value
        or canonical.turning_point_calibrated_probability
        != output.turning_point_calibrated_probability.value
        or canonical.turning_point_calibration_status
        != output.turning_point_calibrated_probability.calibration_status
        or not isinstance(run, PredictionRun)
        or run.prediction_run_id != output.prediction_run_id
        or not run_model_matches
        or run.run_status != "succeeded"
        or run.prediction_origin_time != output.prediction_origin_time
        or not _aware(run.feature_snapshot_time)
        or run.feature_snapshot_time > output.prediction_origin_time
        or not isinstance(run.prediction_horizon, str)
        or f"w{output.horizon_days // 7}" not in run.prediction_horizon.split(",")
        or not isinstance(predictions, list)
    ):
        return False
    selected = getattr(output, f"w{output.horizon_days // 7}")
    if (output.p10, output.p50, output.p90) != (selected.p10, selected.p50, selected.p90):
        return False
    expected_id = prediction_identity(
        output.prediction_run_id,
        output.store_id,
        output.horizon_days // 7,
        output.target_metric,
    )
    matches = [row for row in predictions if isinstance(row, Prediction)
               and row.prediction_id == expected_id]
    if len(matches) != 1:
        return False
    prediction = matches[0]
    return (
        prediction.prediction_run_id == output.prediction_run_id
        and prediction.entity_type == "store" and prediction.entity_id == output.store_id
        and prediction.target_name == output.target_metric
        and prediction.unit == spec.unit
        and (prediction.p10_value, prediction.p50_value, prediction.p90_value)
        == (output.p10, output.p50, output.p90)
        and prediction.explanation_json == {
            "engine_name": output.engine_name, "model_name": output.model_name,
            "model_version": output.model_version, "model_metadata": output.model_metadata,
        }
    )


def _turning_points_bound(output: ForecastOutput) -> bool:
    """Both retained turning-point outputs belong to this exact output version."""
    binding = output.output_binding
    return all(
        isinstance(item, TurningPointOutput) and item.binding == binding
        for item in (output.turning_point_index, output.turning_point_calibrated_probability)
    )


def _turning_point_public(item: TurningPointOutput) -> dict[str, Any]:
    event = item.event_definition
    evidence = item.calibration_evidence
    return {
        "outputKind": item.output_kind,
        "value": item.value,
        "calibrationStatus": item.calibration_status,
        "unobservedReason": item.unobserved_reason,
        "method": item.method,
        "eventDefinition": {
            "eventId": event.get("event_id"), "eventVersion": event.get("event_version"),
            "horizonDays": event.get("horizon_days"), "direction": event.get("direction"),
            "minChangeRatio": event.get("min_change_ratio"),
            "description": event.get("description"),
        },
        "labelMaturityWindowDays": item.label_maturity_window_days,
        "labelMaturesAt": item.label_matures_at.isoformat(),
        "denominator": {
            "kind": item.denominator.get("kind"), "value": item.denominator.get("value"),
            "observationCount": item.denominator.get("observation_count"),
        },
        "calibrationLimitations": list(item.calibration_limitations),
        "calibrationEvidence": None if evidence is None else {
            "datasetId": evidence.get("calibration_dataset_id"),
            "method": evidence.get("calibration_method"),
            "reliabilityMetric": evidence.get("reliability_metric"),
            "reliabilityValue": evidence.get("reliability_value"),
            "labelMaturedThrough": evidence.get("label_matured_through"),
        },
        "asOf": item.as_of.isoformat(), "asOfSource": item.as_of_source,
        "binding": {
            "forecastOutputId": item.binding.forecast_output_id,
            "predictionRunId": item.binding.prediction_run_id,
            "engineName": item.binding.engine_name, "modelName": item.binding.model_name,
            "modelVersion": item.binding.model_version,
            "trainingDatasetSnapshotId": item.binding.training_dataset_snapshot_id,
            "inputDatasetFingerprint": item.binding.input_dataset_fingerprint,
        },
    }


def _quality_at_run(alert: Alert, output: ForecastOutput, run: PredictionRun) -> dict[str, Any]:
    """Project the saved decision, never rerun today's policy or infer freshness."""
    unavailable = {"state": "unavailable", "reason": "RECORDED_QUALITY_GUARD_UNAVAILABLE", "data": None}
    evidence = alert.evidence_json
    parameters = evidence.get("policy_parameters")
    guard = evidence.get("data_quality_guard")
    policy_guard = parameters.get("data_quality_guard") if isinstance(parameters, dict) else None
    if not isinstance(guard, dict) or not isinstance(policy_guard, dict):
        return unavailable
    try:
        # Match the original producer's saved policy normalization. This reads
        # that exact policy snapshot, not a current registry/default threshold.
        maximum = int(policy_guard["max_staleness_days"])
        if output.target_metric != OperationalDimension.REVENUE.value and isinstance(parameters, dict):
            dimensions_cfg = parameters.get("operational_dimensions")
            dim_cfg = dimensions_cfg.get(output.target_metric) if isinstance(dimensions_cfg, dict) else None
            raw_dim_max = dim_cfg.get("max_staleness_days") if isinstance(dim_cfg, dict) else None
            if raw_dim_max is not None:
                if isinstance(raw_dim_max, bool):
                    return unavailable
                maximum = int(raw_dim_max)
        action = str(policy_guard.get("on_violation") or "").strip().upper()
    except (KeyError, TypeError, ValueError, OverflowError):
        return unavailable
    if (
        maximum < 0 or action not in {"SUPPRESS_HIGH_CONFIDENCE", "SUPPRESS_ALERT"}
        or type(guard.get("max_staleness_days")) is not int
        or guard["max_staleness_days"] != maximum
        or "staleness_days" not in guard
        or guard["staleness_days"] is not None and (
            type(guard["staleness_days"]) is not int or guard["staleness_days"] < 0
        )
        or guard["staleness_days"] != output.data_staleness_days
        or type(guard.get("violated")) is not bool
        or guard.get("on_violation") != action
        or evidence.get("threshold_alert_level") not in ("red", "orange", "yellow", "green")
        or not _aware(alert.opened_at) or not _aware(run.feature_snapshot_time)
        or getattr(alert.alert_level, "value", None) not in ("red", "orange", "yellow", "green")
        or not _text(alert.alert_reason_code)
    ):
        return unavailable
    # Verify internal consistency of this saved decision only. A contradiction
    # is unavailable evidence; never replace it with a newly computed decision.
    spec = resolve_operational_dimension(output.target_metric)
    if spec is None or spec.dimension.value != output.target_metric:
        return unavailable
    threshold = evidence["threshold_alert_level"]
    if guard["violated"] != (guard["staleness_days"] is None or guard["staleness_days"] > maximum):
        return unavailable
    level = threshold
    reason = "within_expected_band" if threshold == "green" else spec.alert_reason_code
    if guard["violated"] and action == "SUPPRESS_ALERT":
        level, reason = "green", "data_quality_stale"
    elif guard["violated"] and action == "SUPPRESS_HIGH_CONFIDENCE" and threshold == "red":
        level, reason = "orange", "data_quality_stale"
    if alert.alert_level.value != level or alert.alert_reason_code != reason:
        return unavailable
    return {"state": "recorded", "reason": None, "data": {
        "alertId": alert.alert_id, "forecastOutputId": output.forecast_output_id,
        "predictionRunId": run.prediction_run_id,
        "policy": {"id": alert.policy_id, "version": alert.policy_version,
                   "versionId": alert.policy_version_id},
        "evaluatedAt": alert.opened_at.isoformat(),
        "featureSnapshotTime": run.feature_snapshot_time.isoformat(),
        "maxStalenessDays": maximum, "stalenessDays": guard["staleness_days"],
        "violated": guard["violated"], "onViolation": action,
        "actualAlertLevel": alert.alert_level.value,
        "thresholdAlertLevel": evidence["threshold_alert_level"],
        "alertReasonCode": alert.alert_reason_code,
    }}


def _saved_alert_evidence(alert: Alert) -> dict[str, Any]:
    unavailable = {"state": "unavailable", "reason": "RECORDED_ALERT_EVIDENCE_UNAVAILABLE", "data": None}
    if (getattr(alert.alert_level, "value", None) not in ("red", "orange", "yellow", "green")
            or not _text(alert.alert_reason_code) or not _aware(alert.opened_at)):
        return unavailable
    return {"state": "recorded", "reason": None, "data": {
        "alertId": alert.alert_id, "level": alert.alert_level.value,
        "reasonCode": alert.alert_reason_code, "openedAt": alert.opened_at.isoformat(),
    }}


def _saved_recommendation(handoff: Any, alert: Alert, output: ForecastOutput) -> dict[str, Any]:
    """Read the original policy recommendation, never infer a cause or execute it."""
    unavailable = {"state": "unavailable", "reason": "RECORDED_RECOMMENDATION_UNAVAILABLE", "data": None}
    if (
        not isinstance(handoff, InterventionHandoff)
        or _saved_alert_evidence(alert)["state"] != "recorded"
        or handoff.handoff_id != _stable_id("intervention-handoff", alert.alert_id)
        or handoff.tenant_id != output.tenant_id or handoff.tenant_id != alert.tenant_id
        or handoff.store_id != output.store_id or handoff.store_id != alert.store_id
        or handoff.alert_id != alert.alert_id or not _aware(handoff.created_at)
        or handoff.status not in ("proposed", "dispatched")
        or not isinstance(handoff.action_set_json, dict)
    ):
        return unavailable
    saved = handoff.action_set_json
    actions = saved.get("recommended_actions")
    # Original producer's action vocabulary, not another recommendation rule.
    vocabulary = FORECAST_RECOMMENDED_ACTIONS
    if (
        saved.get("trigger_alert_level") != getattr(alert.alert_level, "value", None)
        or saved.get("trigger_reason_code") != alert.alert_reason_code
        or saved.get("evidence") != alert.evidence_json
        or not isinstance(actions, list) or not actions
        or not all(isinstance(action, str) and action in vocabulary for action in actions)
        or len(set(actions)) != len(actions)
    ):
        return unavailable
    return {"state": "recorded", "reason": None, "data": {
        "handoffId": handoff.handoff_id, "alertId": alert.alert_id,
        "forecastOutputId": output.forecast_output_id, "predictionRunId": output.prediction_run_id,
        "policy": {"id": alert.policy_id, "version": alert.policy_version,
                   "versionId": alert.policy_version_id},
        "createdAt": handoff.created_at.isoformat(), "handoffStatus": handoff.status,
        "actionIds": list(actions),
    }}


def current_issue_forecast(
    *, issue: dict[str, Any], tenant_id: str, repository: Any, engine: Any,
) -> dict[str, Any]:
    """Called inside the existing route transaction, after current issue ABAC.

    A missing optional forecast leaves the authorized issue workflow usable.
    SQL failures raise through the transaction so an aborted PG transaction is
    rolled back before the route emits its established safe 503 envelope.
    """
    source = issue.get("sourceRef")
    if (
        not _text(issue.get("storeId"))
        or issue.get("source") != "forecastOps" or not isinstance(source, dict)
        or source.get("kind") != "forecastops.alert" or not _text(source.get("id"))
        or issue.get("id") != "ISS-FC-" + source["id"]
    ):
        return _unavailable(issue.get("id"), issue.get("storeId"))
    return recorded_alert_forecast(
        alert_id=source["id"], store_id=issue["storeId"], tenant_id=tenant_id,
        repository=repository, engine=engine, issue_id=issue["id"],
    )


_ROOT_CAUSE_UNPRODUCED = {"state": "unavailable", "reason": "ROOT_CAUSE_CANDIDATE_UNPRODUCED",
                          "causeCandidate": None, "evidenceStrength": None, "dataConfidence": None}


def with_root_cause(forecast: dict[str, Any], assessment: Any, *, tenant_id: str) -> dict[str, Any]:
    """Show the diagnostic reader's Stage C judgement on an issue forecast.

    ``forecast`` is a ``current_issue_forecast`` result; ``assessment`` is
    the reader's judgement of the same issue, or ``None`` when the reader
    denied or could not read its sources (ROOT_CAUSE_EVIDENCE_UNAVAILABLE).
    It is shown only when its judged identity is this exact recorded
    Forecast. An unrecorded forecast is returned unchanged.
    """
    if forecast.get("status") != "recorded":
        return forecast
    data = forecast["data"]
    data["rootCause"] = (
        {**_ROOT_CAUSE_UNPRODUCED, "reason": "ROOT_CAUSE_EVIDENCE_UNAVAILABLE"}
        if assessment is None else _root_cause(
            assessment, tenant_id=tenant_id, store_id=forecast["storeId"],
            issue_id=forecast["issueId"], data=data,
        )
    )
    return forecast


def _root_cause(
    assessment: Any, *, tenant_id: str, store_id: str, issue_id: str, data: dict[str, Any],
) -> dict[str, Any]:
    """Display one Stage C assessment of exactly the Forecast in ``data``.

    No judgement is re-derived or ranked here: each family keeps its state,
    rule reason, calculation, cited recorded sources and limitations. A
    judgement of another tenant, store, issue, alert, output or origin is
    never shown; the reserved candidate stays unproduced instead.
    """
    if (
        type(assessment) is not RootCauseAssessment
        or (assessment.tenant_id, assessment.store_id, assessment.issue_id,
            assessment.alert_id, assessment.forecast_output_id)
        != (tenant_id, store_id, issue_id, data["alertId"], data["forecastOutputId"])
        or assessment.prediction_origin_time != datetime.fromisoformat(data["predictionOriginTime"])
        or tuple(row.category for row in assessment.judgements) != CAUSE_CATEGORIES
    ):
        return {**_ROOT_CAUSE_UNPRODUCED, "reason": "ROOT_CAUSE_SOURCE_MISMATCH"}
    return {
        "state": "assessed", "reason": None,
        "assessmentId": assessment.assessment_id, "methodId": assessment.method_id,
        "methodVersion": assessment.method_version, "parameterSha256": assessment.parameter_sha256,
        "evidenceId": assessment.evidence_id, "sourceSha256": assessment.source_sha256,
        "predictionOriginTime": assessment.prediction_origin_time.isoformat(),
        "observationWindow": {"start": assessment.window_start.isoformat(),
                              "end": assessment.window_end.isoformat()},
        # Rules over recorded evidence: no causal effect size, no validated accuracy.
        "causalEffectEstimated": False, "accuracyValidated": False,
        "judgements": [{
            "category": row.category, "state": row.state, "reasonCode": row.reason_code,
            "rationale": row.rationale, "calculation": dict(row.calculation),
            "evidence": [{
                "role": ref.role, "sourceKind": ref.source_kind, "sourceId": ref.source_id,
                "sourceVersion": ref.source_version, "recordedAt": ref.recorded_at.isoformat(),
                "observedStart": ref.observed_start.isoformat(),
                "observedEnd": ref.observed_end.isoformat(),
            } for ref in row.evidence],
            "limitations": list(row.limitations),
        } for row in assessment.judgements],
    }


def _unavailable(issue_id: Any, store_id: Any) -> dict[str, Any]:
    return {
        "status": "unavailable", "reason": "CURRENT_FORECAST_SOURCE_UNAVAILABLE",
        "issueId": issue_id, "storeId": store_id, "data": None,
    }


def recorded_alert_forecast(
    *, alert_id: str, store_id: str, tenant_id: str, repository: Any, engine: Any,
    issue_id: str | None = None,
) -> dict[str, Any]:
    """One saved alert's exact recorded output, joins and saved decision.

    The single verification rule behind an issue's forecast and behind the
    diagnostic reader's same-store dimension signals. ``issue_id`` is echoed
    only; the caller owns issue identity and current-scope authorization.
    """
    result = _unavailable(issue_id, store_id)
    if (
        not _text(tenant_id) or not _text(store_id) or not _text(alert_id)
        or not isinstance(repository, DurableForecastOpsRepository)
        or getattr(getattr(repository, "_store", None), "engine", None) is not engine
        or getattr(getattr(repository, "_store", None), "tenant_id", tenant_id) != tenant_id
    ):
        return result
    try:
        alert = repository.get_alert(tenant_id, alert_id)
        if (
            not isinstance(alert, Alert) or alert.alert_id != alert_id
            or alert.tenant_id != tenant_id or alert.store_id != store_id
            or not all(_text(value) for value in (
                alert.policy_id, alert.policy_version, alert.policy_version_id,
            ))
        ):
            return result
        history = repository.history(tenant_id, store_id)
        if not isinstance(history, list) or not all(isinstance(row, ForecastOutput) for row in history):
            return result
        candidates = [row for row in history if row.tenant_id == tenant_id
                      and row.store_id == store_id
                      and _stable_id("forecast-alert", row.forecast_output_id,
                                     alert.policy_version_id) == alert.alert_id]
        if len(candidates) != 1:
            return result
        output = candidates[0]
        if type(output.horizon_days) is not int or output.forecast_output_id != forecast_output_identity(
            output.prediction_run_id,
            tenant_id,
            output.store_id,
            output.horizon_days // 7,
            output.target_metric,
        ) or not _matches_alert(alert, output):
            return result
        canonical = repository.get_canonical_forecast(tenant_id, output.forecast_output_id)
        run = repository.get_prediction_run(tenant_id, output.prediction_run_id)
        predictions = repository.get_predictions(tenant_id, output.prediction_run_id)
        if not isinstance(predictions, list):
            return result
        # One input saves one selected-horizon Prediction; its domain output
        # still contains all four bands. Do not invent three missing rows.
        # If another horizon was actually requested in this run, however, its
        # real domain/canonical/Prediction records cannot contradict the band
        # being returned here or be silently ignored as an orphan.
        related = [row for row in history if row.tenant_id == tenant_id
                   and row.store_id == output.store_id
                   and row.prediction_run_id == output.prediction_run_id
                   and row.target_metric == output.target_metric]
        counterparts = []

        for weeks in _WEEKS:
            identity = forecast_output_identity(
                output.prediction_run_id,
                tenant_id,
                output.store_id,
                weeks,
                output.target_metric,
            )
            domain = [row for row in related if row.horizon_days == weeks * 7]
            if any(row.forecast_output_id != identity for row in domain):
                return result
            native = canonical if identity == output.forecast_output_id else repository.get_canonical_forecast(tenant_id, identity)
            prediction_id = prediction_identity(
                output.prediction_run_id,
                output.store_id,
                weeks,
                output.target_metric,
            )
            matching_predictions = [row for row in predictions if isinstance(row, Prediction)
                                    and row.prediction_id == prediction_id]
            if not domain and native is None and not matching_predictions:
                continue
            if len(domain) != 1 or len(matching_predictions) != 1 or native is None:
                return result
            counterparts.append((weeks, domain[0], native))
        if any(type(row.horizon_days) is not int
               or row.horizon_days not in tuple(weeks * 7 for weeks in _WEEKS) for row in related):
            return result
        run_model_versions = {
            row.model_version
            for row in history
            if row.tenant_id == tenant_id
            and row.store_id == output.store_id
            and row.prediction_run_id == output.prediction_run_id
        }
        handoff = repository.get_handoff(
            tenant_id, _stable_id("intervention-handoff", alert.alert_id),
        )
    except Exception as exc:
        raise StoreOpsLiveDataUnavailable("Current ForecastOps source read unavailable") from exc
    try:
        if not _joined_output(
            output, canonical, run, predictions, run_model_versions=run_model_versions,
        ):
            return result
        binding = _binding(output)
        producer_binding = _producer_binding(output) if binding is None else None
        if binding is None and producer_binding is None:
            result["reason"] = "RECORDED_PRODUCTION_MODEL_BINDING_UNAVAILABLE"
            return result
        for weeks, counterpart, native in counterparts:
            band = getattr(output, f"w{weeks}")
            if (
                not _joined_output(
                    counterpart, native, run, predictions, run_model_versions=run_model_versions,
                )
                or (_binding(counterpart) is None and _producer_binding(counterpart) is None)
                or (counterpart.p10, counterpart.p50, counterpart.p90)
                != (band.p10, band.p50, band.p90)
            ):
                return result
    except (AttributeError, TypeError, ValueError, OverflowError):
        # Malformed retained values are not a model result. This contains no
        # database access; SQL failures above still roll back at the route.
        return result
    spec = resolve_operational_dimension(output.target_metric)
    if spec is None:
        return result
    # An event-rule output is one observed window, not a forecast. Its value
    # is kept in the NOT NULL band columns for storage integrity only; the read
    # model never presents it as P10/P50/P90 per 4/8/12/24-week horizon.
    observed = producer_binding is not None
    details = output.calculation_details if isinstance(output.calculation_details, dict) else {}
    window_start = details.get("window_start") if observed else None
    window_end = details.get("window_end") if observed else None
    source_snapshot_ids = list(output.source_snapshot_ids)
    result.update(status="recorded", reason=None, data={
        "alertId": alert.alert_id, "forecastOutputId": output.forecast_output_id,
        "predictionRunId": output.prediction_run_id, "forecastVersion": output.forecast_version,
        "targetMetric": output.target_metric,
        "dimension": spec.to_public_dict(),
        "valueKind": OBSERVED_WINDOW_VALUE_KIND if observed else "forecast",
        "observationWindow": {
            "window": spec.window,
            "start": window_start if _text(window_start) else None,
            "end": window_end if _text(window_end) else None,
        } if observed else None,
        "bands": [] if observed else [
            {"horizonWeeks": weeks, **getattr(output, f"w{weeks}").to_dict()}
            for weeks in _WEEKS
        ],
        "actualRevenue": output.actual_revenue,
        "siteScoreBaselineP50": output.sitescore_baseline_p50,
        "siteScoreGapRatio": output.sitescore_gap_ratio,
        "metricValue": (
            output.metric_value if output.metric_value is not None else output.sitescore_gap_ratio
        ),
        "metricNumerator": (
            output.metric_numerator if output.metric_numerator is not None else output.actual_revenue
        ),
        "metricDenominator": (
            output.metric_denominator
            if output.metric_denominator is not None
            else output.sitescore_baseline_p50
        ),
        "sourceEventIds": list(output.source_event_ids),
        "dataProvenance": output.data_provenance,
        "sourceClassification": _source_classification(
            output.data_provenance or (producer_binding or {}).get("dataProvenance"),
            source_snapshot_ids, (binding or {}).get("dataset_snapshot_id"),
        ),
        "modelTrained": binding is not None,
        "calculationDetails": dict(output.calculation_details),
        "trajectoryClass": output.trajectory_class,
        "turningPointIndex": _turning_point_public(output.turning_point_index),
        "turningPointCalibratedProbability": _turning_point_public(
            output.turning_point_calibrated_probability
        ),
        "predictionOriginTime": output.prediction_origin_time.isoformat(),
        "scoredAt": output.scored_at.isoformat(), "featureVersion": output.feature_version,
        "sourceSnapshotIds": source_snapshot_ids,
        "dataQualityScore": output.data_quality_score,
        "dataStalenessDays": output.data_staleness_days,
        "featureSnapshotTime": run.feature_snapshot_time.isoformat(),
        "qualityAtRun": _quality_at_run(alert, output, run),
        "alertAtRun": _saved_alert_evidence(alert),
        "recommendationAtAlert": _saved_recommendation(handoff, alert, output),
        "rootCause": dict(_ROOT_CAUSE_UNPRODUCED),
        "modelBinding": binding,
        "producerBinding": producer_binding,
        "policy": {"id": alert.policy_id, "version": alert.policy_version,
                   "versionId": alert.policy_version_id},
    })
    return result


def build_forecast_report_document(forecast_envelope: Mapping[str, Any]) -> dict[str, Any]:
    """The verified forecast read itself, plus provenance and limitations.

    Every field the screen reads is carried verbatim, so an observed window
    stays an observation and an unavailable value stays unavailable.
    """
    if forecast_envelope.get("status") != "recorded" or not isinstance(forecast_envelope.get("data"), dict):
        raise ValueError("FORECAST_REPORT_UNAVAILABLE")
    data = dict(forecast_envelope["data"])
    # The classification the screen shows, not a second one computed here.
    provenance = data.pop("sourceClassification")
    recorded = data["dataProvenance"] or (data["producerBinding"] or {}).get("dataProvenance")
    limitations = [
        "Model stage or execution engine does not establish SIMULATED or external observed data provenance.",
    ]
    if recorded == _UNVERIFIED_REAL:
        limitations.append(
            "REAL is the word submitted with the events, not a server-verified source; "
            "it does not establish observed data provenance."
        )
    if data["valueKind"] == OBSERVED_WINDOW_VALUE_KIND:
        limitations.append("This is one observed window from an untrained event rule, not a forecast.")
    limitations.append(
        "Root-cause judgements are rules over recorded evidence; no causal effect or accuracy is claimed."
        if data["rootCause"]["state"] == "assessed"
        else "Root-cause judgement is unavailable and has not been synthesized."
    )
    limitations.append("Realized post-forecast outcome is not included in this report.")
    return {
        **data,
        "schema": "forecastops.issue-report.v1",
        "issueId": forecast_envelope["issueId"],
        "storeId": forecast_envelope["storeId"],
        "recordedDataProvenance": recorded,
        "dataProvenance": provenance,
        "limitations": limitations,
    }


def render_forecast_report(forecast_envelope: Mapping[str, Any], format: str) -> tuple[EvidenceArtifact, str]:
    """Render an already verified forecast envelope to JSON, CSV, or PDF without recalculation."""
    if format not in {"json", "csv", "pdf"}:
        raise EvidenceArtifactUnavailable("unsupported forecast report format")
    document = build_forecast_report_document(forecast_envelope)
    canonical_bytes = json.dumps(
        document, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
    if format == "json":
        return EvidenceArtifact(canonical_bytes, canonical_sha256, "application/json"), canonical_sha256
    if format == "csv":
        content = _csv_bytes(_report_rows(document))
        return EvidenceArtifact(content, hashlib.sha256(content).hexdigest(), "text/csv"), canonical_sha256
    dimension, provenance = document["dimension"], document["dataProvenance"]
    window = document["observationWindow"]
    title = "Recorded Store Ops Forecast Report (4 / 8 / 12 / 24 weeks)" if window is None else (
        "Recorded Store Ops Observed Window Report (not a forecast)\n"
        f"Window {window['window']}: {window['start']} to {window['end']}"
    )
    header = (
        f"{title}\n"
        f"Store: {document['storeId']}  Output: {document['forecastOutputId']}  v{document['forecastVersion']}\n"
        f"{dimension['label']} ({document['targetMetric']}): {document['metricValue']} {dimension['metricValueUnit']}"
        f" [{dimension['formulaLabel']}]\n"
        f"{dimension['numeratorLabel']}: {document['metricNumerator']} {dimension['numeratorUnit']};"
        f" {dimension['denominatorLabel']}: {document['metricDenominator']} {dimension['denominatorUnit']}\n"
        f"Data provenance: business={provenance['businessData']}, external={provenance['externalData']} "
        f"(basis={provenance['classificationBasis']}).\n"
        "Model execution mode does not establish SIMULATED or external observed data provenance.\n\n"
    )
    text = header + json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    return _pdf(text), canonical_sha256


def _report_rows(document: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per forecast horizon, or one observed window plus its raw events."""
    quality = document["qualityAtRun"]
    guard = quality["data"] or {}
    model, producer = document["modelBinding"] or {}, document["producerBinding"] or {}
    dimension, provenance = document["dimension"], document["dataProvenance"]
    root_cause = document["rootCause"]
    index, probability = document["turningPointIndex"], document["turningPointCalibratedProbability"]
    identity = {
        "store_id": document["storeId"], "value_kind": document["valueKind"],
        "target_metric": document["targetMetric"], "dimension_label": dimension["label"],
        "light_dimension": dimension["lightDimension"],
        "forecast_output_id": document["forecastOutputId"], "prediction_run_id": document["predictionRunId"],
        "data_provenance_business": provenance["businessData"],
        "data_provenance_external": provenance["externalData"],
        "data_provenance_basis": provenance["classificationBasis"],
        "data_provenance_reason": provenance["reasonCode"],
    }
    summary = {
        **identity,
        "metric_value": document["metricValue"], "metric_value_unit": dimension["metricValueUnit"],
        "metric_numerator": document["metricNumerator"], "numerator_label": dimension["numeratorLabel"],
        "numerator_unit": dimension["numeratorUnit"],
        "metric_denominator": document["metricDenominator"], "denominator_label": dimension["denominatorLabel"],
        "denominator_unit": dimension["denominatorUnit"],
        "feature_version": document["featureVersion"], "policy_version_id": document["policy"]["versionId"],
        "prediction_origin_time": document["predictionOriginTime"], "scored_at": document["scoredAt"],
        "feature_snapshot_time": document["featureSnapshotTime"],
        "source_snapshot_ids": ";".join(document["sourceSnapshotIds"]),
        "source_event_ids": ";".join(document["sourceEventIds"]),
        "data_provenance_recorded": document["recordedDataProvenance"],
        "data_quality_score": document["dataQualityScore"], "data_staleness_days": document["dataStalenessDays"],
        "model_trained": document["modelTrained"],
        **{key: model.get(key) for key in (
            "model_id", "model_name", "model_version", "model_stage", "model_engine", "artifact_sha256",
            "dataset_snapshot_id", "feature_schema_version", "label_version", "registry_version",
        )},
        "producer_kind": producer.get("producerKind"), "producer_name": producer.get("producerName"),
        "producer_version": producer.get("producerVersion"), "producer_engine": producer.get("engine"),
        "quality_guard_state_at_run": quality["state"], "quality_evaluated_at": guard.get("evaluatedAt"),
        "quality_max_staleness_days": guard.get("maxStalenessDays"),
        "quality_violated_at_run": guard.get("violated"), "quality_on_violation": guard.get("onViolation"),
        "actual_alert_level_at_run": guard.get("actualAlertLevel"),
        "threshold_alert_level_at_run": guard.get("thresholdAlertLevel"),
        "alert_reason_code": guard.get("alertReasonCode"),
        "root_cause_state": root_cause["state"], "root_cause_reason": root_cause["reason"],
        "root_cause_assessment_id": root_cause.get("assessmentId"),
        "root_cause_judgements": ";".join(
            f"{row['category']}={row['state']}:{row['reasonCode']}" for row in root_cause.get("judgements", ())
        ) or None,
    }
    window = document["observationWindow"]
    if window is None:
        return [{
            **summary, "row_kind": "forecast_horizon",
            "horizon_weeks": band["horizonWeeks"], "p10": band["p10"], "p50": band["p50"], "p90": band["p90"],
            "forecast_unit": dimension["unit"],
            "actual_revenue": document["actualRevenue"],
            "sitescore_baseline_p50": document["siteScoreBaselineP50"],
            "sitescore_gap_ratio": document["siteScoreGapRatio"],
            "trajectory_class": document["trajectoryClass"],
            "turning_point_heuristic_index": index["value"],
            "turning_point_heuristic_index_calibration_status": index["calibrationStatus"],
            "turning_point_heuristic_index_unobserved_reason": index["unobservedReason"],
            "turning_point_calibrated_probability": probability["value"],
            "turning_point_calibration_status": probability["calibrationStatus"],
            "turning_point_calibrated_probability_unobserved_reason": probability["unobservedReason"],
        } for band in document["bands"]]
    # Raw events are adopted only when they are exactly this output's own.
    events = document["calculationDetails"].get("source_events")
    retained = (
        isinstance(events, list) and bool(events) and all(isinstance(event, dict) for event in events)
        and [event.get("event_id") for event in events] == document["sourceEventIds"]
    )
    observed = {
        "observation_window": window["window"], "window_start": window["start"], "window_end": window["end"],
        "source_events_state": "recorded" if retained else "unavailable",
    }
    return [
        {**summary, **observed, "row_kind": "observed_window"},
        *({
            **identity, **observed, "row_kind": "source_event",
            **{key if key.startswith("event_") else f"event_{key}": value for key, value in event.items()},
        } for event in (events if retained else ())),
    ]
