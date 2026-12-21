"""Growth workspace application service for the Operator Console.

Manages three entry-point paths for creating a Growth Action draft:
  1. Via the "建立草稿" button on a PriceOps recommendation row
     → POST /operator/growth/actions  (with source_recommendation_id)
  2. Via the PriceOps recommendations entry point (same endpoint, payload driven)
  3. Via the direct "new action" entry point (same endpoint, no recommendation seed)

Five-step Draft Builder contract (browser side):
  step 1 — name + objective
  step 2 — segment selection
  step 3 — targetLift + observationWindowDays
  step 4 — rationale + rollbackPlan
  step 5 — review + submit (calls this service)

Conflict Gate:
  HARD_CONSTRAINT_FAILED recommendations block draft creation at the API layer —
  the service raises GrowthPolicyError so the HTTP layer returns 422.

Lifecycle:
  DRAFT → APPROVED → EXECUTED → OBSERVING → OUTCOME_READY → CLOSED
  Ineffective and inconclusive actions may not transition to CLOSED directly —
  the service enforces this via GrowthCloseoutGateError (409).

Not changing: auth/RBAC engine, shared audit module, persistence adapters.
Composes with: apps/api/app/routes/operator_modules/growth.py route module.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from shared.audit.events import AuditEvent, InMemoryAuditLog
from shared.governance.evidence import coerce_evidence_level, meets_causal_threshold
from shared.governance.vocabularies import EvidenceLevel

# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class GrowthError(Exception):
    """Base Growth service error."""


class GrowthNotFound(GrowthError):
    """Requested Growth resource does not exist."""


class GrowthConflict(GrowthError):
    """Lifecycle transition is invalid for the current action state."""


class GrowthPolicyError(GrowthError):
    """Policy-controlled Growth action was rejected (e.g. hard constraint)."""


class GrowthCloseoutGateError(GrowthConflict):
    """Closeout blocked: action is not EFFECTIVE and cannot be closed directly."""


# ---------------------------------------------------------------------------
# Domain constants
# ---------------------------------------------------------------------------

_ACTIVE_STATUSES = {
    "PENDING_APPROVAL",
    "APPROVED",
    "SCHEDULED",
    "RUNNING",
    "EXECUTED",
    "OBSERVING",
    "OUTCOME_READY",
}
_OUTCOME_STAGES = {"OUTCOME_READY", "CLOSED"}

# Canonical R4 Growth lifecycle (package 6 design):
#   DRAFT → PENDING_APPROVAL → APPROVED → SCHEDULED → RUNNING → OBSERVING
#         → OUTCOME_READY → CLOSED, with an INEFFECTIVE branch back to DRAFT.
# EXECUTED is retained as a backward-compatible alias for RUNNING so earlier
# callers/tests that drove DRAFT→APPROVED→EXECUTED keep working.
_LIFECYCLE_TRANSITIONS: dict[str, set[str]] = {
    "DRAFT": {"PENDING_APPROVAL", "APPROVED", "CANCELLED"},
    "PENDING_APPROVAL": {"APPROVED", "DRAFT", "CANCELLED"},
    "APPROVED": {"SCHEDULED", "EXECUTED", "CANCELLED"},
    "SCHEDULED": {"RUNNING", "CANCELLED"},
    "RUNNING": {"OBSERVING"},
    "EXECUTED": {"OBSERVING"},
    "OBSERVING": {"OUTCOME_READY"},
    "OUTCOME_READY": {"CLOSED", "INEFFECTIVE", "OBSERVING"},
    "INEFFECTIVE": {"DRAFT"},
    "CLOSED": set(),
    "CANCELLED": set(),
}

# The three canonical create-entry draft types (package 6 entry cards) plus
# AdLift-backed growth actions linked to persisted incrementality reports/jobs.
_DRAFT_TYPES = {"offpeak", "winback", "priceops", "adlift"}

# Statuses that count as "an active campaign" for conflict detection.
_CONFLICT_ACTIVE_STATUSES = {
    "PENDING_APPROVAL",
    "APPROVED",
    "SCHEDULED",
    "RUNNING",
    "OBSERVING",
}

# Single-campaign budget ceiling; above this a second-level approval is needed.
_BUDGET_SECOND_APPROVAL_CEILING = 50000


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _new_audit_id(prefix: str) -> str:
    return f"AUD-{prefix}-{uuid.uuid4().hex[:8].upper()}"


def _new_action_id() -> str:
    return f"growth-{uuid.uuid4().hex[:8]}"


def _clone(value: Any) -> Any:
    return copy.deepcopy(value)


# ---------------------------------------------------------------------------
# Effectiveness gate (mirrors growthViewModel.ts logic for backend enforcement)
# ---------------------------------------------------------------------------


def _judge_effectiveness(
    status: str,
    observed_lift: float | None,
    target_lift: float,
    evidence_level: EvidenceLevel | str | None,
) -> str:
    """Classify effectiveness: PENDING | EFFECTIVE | INEFFECTIVE | INCONCLUSIVE.

    "Evidence strong enough to call the lift real" is asked of
    shared.governance.evidence, which holds the single CAUSAL_MIN_EVIDENCE
    threshold, rather than spelled out here as a list of the weak rungs.
    Listing them inverts the rule: a rung added to the ladder would then be
    silently promoted to sufficient by this function's omission of it.

    Unrated is inconclusive, not effective: a campaign whose evidence nobody
    assessed has not been shown to work, and before ADR-0004 it defaulted to
    "medium" and closed as if it had.
    """
    if status not in _OUTCOME_STAGES or observed_lift is None:
        return "PENDING"
    if observed_lift <= 0:
        return "INEFFECTIVE"
    if not meets_causal_threshold(evidence_level) or observed_lift < target_lift:
        return "INCONCLUSIVE"
    return "EFFECTIVE"


def _observation_window(action: dict[str, Any]) -> dict[str, Any]:
    """Read the server-recorded execution window; legacy status is no clock."""
    observed = datetime.fromisoformat(_now_iso().replace("Z", "+00:00"))
    result: dict[str, Any] = {"status": "UNAVAILABLE", "startedAt": None,
                              "endsAt": None, "days": None, "observedAt": observed.isoformat()}
    days = action.get("observationWindowFrozenDays")
    if type(days) is not int or not 1 <= days <= 365:
        return result
    try:
        start = datetime.fromisoformat(action["observationStartedAt"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(action["observationEndsAt"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError):
        return result
    if (start.tzinfo is None or end.tzinfo is None or observed.tzinfo is None
            or start.utcoffset() is None or end.utcoffset() is None
            or end - start != timedelta(days=days) or observed < start):
        return result
    return {"status": "MATURE" if observed >= end else "OBSERVING",
            "startedAt": start.isoformat(), "endsAt": end.isoformat(),
            "days": days, "observedAt": observed.isoformat()}


def _normalize_optional_id(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def enrich_action_with_adlift(
    action: dict[str, Any],
    *,
    adlift_repository: Any | None = None,
    job_queue: Any | None = None,
    intervention_workflow: Any | None = None,
    principal: Any | None = None,
    tenant_id: str | None = None,
    correlation_id: str = "",
) -> dict[str, Any]:
    """Attach persisted AdLift report/job and maturity readback to a linked action.

    Read-only composition over existing canonical owners; never creates a second
    report store, never fabricates demo metrics, and refuses cross-tenant data.
    """
    campaign_id = _normalize_optional_id(action.get("campaignId"))
    requested_job_id = _normalize_optional_id(action.get("adliftJobId"))
    intervention_id = _normalize_optional_id(action.get("interventionId"))
    if not (campaign_id or requested_job_id or intervention_id):
        return action

    effective_tenant = (
        tenant_id
        or getattr(getattr(principal, "scope", None), "tenant_id", None)
        or getattr(principal, "tenant_id", None)
    )

    intervention = None
    intervention_blocked = False
    if intervention_workflow is not None and intervention_id:
        candidate = intervention_workflow.get(intervention_id)
        if candidate is not None:
            case_tenant = None
            resolver = getattr(intervention_workflow, "_resolve_case_tenant_for_readback", None)
            if callable(resolver):
                case_tenant = resolver(candidate)
            if effective_tenant is not None and case_tenant != effective_tenant:
                intervention_blocked = True
            else:
                intervention = candidate
                if not campaign_id:
                    budget_binding = candidate.action_spec.get("campaign_budget_binding")
                    action_binding = candidate.action_spec.get("action_outcome_binding")
                    if isinstance(budget_binding, dict) and budget_binding.get("campaign_id"):
                        campaign_id = _normalize_optional_id(str(budget_binding["campaign_id"]))
                    elif isinstance(action_binding, dict) and action_binding.get("source_module") == "adlift":
                        campaign_id = _normalize_optional_id(str(action_binding.get("action_ref") or ""))

    authority = getattr(intervention_workflow, "campaign_budget_authority", None)
    resolved_job_id = requested_job_id
    if not resolved_job_id and intervention is not None and authority is not None:
        binding = intervention.action_spec.get("campaign_budget_binding")
        if isinstance(binding, dict) and binding.get("campaign_id") and binding.get("configuration_revision"):
            try:
                repo = authority._repo(effective_tenant or binding.get("tenant_id"))
                row = repo.native_round(binding["campaign_id"], binding["configuration_revision"])
                if row is not None and isinstance(row[0].outcome, dict):
                    resolved_job_id = _normalize_optional_id(row[0].outcome.get("job_id"))
            except Exception:
                pass

    receipt: dict[str, Any] | None = None
    receipt_report: dict[str, Any] | None = None
    job_status: str | None = None
    job_blocked = False
    if not intervention_blocked and job_queue is not None and resolved_job_id:
        from shared.infrastructure.persistence.job_receipts import (
            JobReceiptIncompleteError,
            TenantScopedJobReceiptStore,
        )

        receipt_tenant = effective_tenant or "__local__"
        store = TenantScopedJobReceiptStore(queue=job_queue, service="adlift.incrementality")
        try:
            candidate_receipt = store.get(receipt_tenant, resolved_job_id)
        except JobReceiptIncompleteError:
            candidate_receipt = None
            job_status = "incomplete"
        if candidate_receipt is None:
            if requested_job_id:
                job_blocked = True
        else:
            if "_canonical_adlift_bound_job" in candidate_receipt:
                if authority is None or principal is None:
                    job_blocked = True
                else:
                    try:
                        from shared.auth import Action as AuthAction

                        authority.authorize_bound_job(
                            principal,
                            candidate_receipt,
                            action=AuthAction.VIEW,
                            correlation_id=correlation_id,
                        )
                        receipt = candidate_receipt
                    except Exception:
                        job_blocked = True
            else:
                receipt = candidate_receipt
        if receipt is not None:
            job_status = str(receipt.get("status") or "succeeded")
            raw_reports = receipt.get("reports")
            if isinstance(raw_reports, list):
                if campaign_id:
                    receipt_report = next(
                        (r for r in raw_reports if isinstance(r, dict) and r.get("campaign_id") == campaign_id),
                        None,
                    )
                elif len(raw_reports) == 1 and isinstance(raw_reports[0], dict):
                    receipt_report = raw_reports[0]
                    campaign_id = _normalize_optional_id(str(receipt_report.get("campaign_id") or ""))

    report_dict: dict[str, Any] | None = None
    if not intervention_blocked and not job_blocked:
        report_obj = None
        if authority is not None and principal is not None and campaign_id:
            try:
                report_obj = authority.current_reports(
                    principal,
                    correlation_id=correlation_id,
                    campaign_id=campaign_id,
                )
            except Exception:
                report_obj = None
        elif adlift_repository is not None and campaign_id:
            pinned_id = getattr(getattr(intervention, "outcome", None), "report_id", None)
            pinned_ver = getattr(getattr(intervention, "outcome", None), "report_version", None)
            if pinned_id and pinned_ver:
                history = adlift_repository.history(campaign_id)
                report_obj = next(
                    (
                        item for item in history
                        if item.report_id == pinned_id and item.report_version == pinned_ver
                    ),
                    None,
                )
            else:
                report_obj = adlift_repository.latest_for_campaign(campaign_id)
        if report_obj is not None:
            report_dict = report_obj.to_dict() if hasattr(report_obj, "to_dict") else dict(report_obj)
        if receipt_report is not None and (
            report_dict is None
            or (requested_job_id and receipt_report.get("report_id") != report_dict.get("report_id"))
        ):
            report_dict = receipt_report

    observation_mature: bool | None = None
    outcome_qualified: bool | None = None
    disqualification_reasons: list[str] = []
    audit_event_id: str | None = None
    if intervention is not None:
        if intervention.effect is not None:
            observation_mature = bool(intervention.effect.observation_mature)
            outcome_qualified = bool(intervention.effect.outcome_qualified)
            disqualification_reasons = list(intervention.effect.disqualification_reasons)
            audit_event_id = intervention.effect.audit_event_id or None
        elif intervention.observation_window is not None:
            observation_mature = bool(intervention.observation_window.is_mature(now=datetime.now(UTC)))
        maturity_status = (
            "MATURE" if observation_mature is True else "IMMATURE" if observation_mature is False else "UNAVAILABLE"
        )
    else:
        obs_status = _observation_window(action)["status"]
        if obs_status == "MATURE":
            maturity_status = "MATURE"
            observation_mature = True
        elif obs_status == "OBSERVING":
            maturity_status = "IMMATURE"
            observation_mature = False
        else:
            maturity_status = "UNAVAILABLE"
            observation_mature = None

    adlift_payload: dict[str, Any] = {
        "status": "AVAILABLE" if (report_dict is not None or receipt is not None) else "UNAVAILABLE",
        "campaignId": campaign_id,
        "jobId": resolved_job_id if (receipt is not None or not job_blocked) else requested_job_id,
        "jobStatus": job_status,
        "reportId": report_dict.get("report_id") if report_dict else None,
        "reportVersion": report_dict.get("report_version") if report_dict else None,
        "interventionId": intervention.intervention_id if intervention is not None else intervention_id,
        "interventionStatus": intervention.status.value if intervention is not None else None,
        "reportEndpoint": f"/api/v1/adlift/reports/{campaign_id}" if campaign_id else None,
        "jobEndpoint": (
            f"/api/v1/adlift/incrementality-jobs/{resolved_job_id}"
            if resolved_job_id and not job_blocked
            else None
        ),
        "dataSource": "SIMULATED",
        "banditEnabled": False,
        "maturityStatus": maturity_status,
        "observationMature": observation_mature,
        "outcomeQualified": outcome_qualified,
        "disqualificationReasons": disqualification_reasons,
        "auditEventId": audit_event_id,
    }
    if report_dict is not None:
        control_ids = list(report_dict.get("control_store_ids") or ())
        eff_controls = report_dict.get("effective_control_count")
        if eff_controls is None:
            eff_controls = len(control_ids)
        placebo = report_dict.get("placebo_test")
        adlift_payload.update(
            {
                "measurementMethod": report_dict.get("measurement_method"),
                "matchingMode": report_dict.get("matching_mode"),
                "treatmentStoreIds": list(report_dict.get("treatment_store_ids") or ()),
                "controlStoreIds": control_ids,
                "effectiveControlCount": int(eff_controls),
                "preTrendStatus": report_dict.get("pre_trend_status"),
                "placeboStatus": placebo.get("status") if isinstance(placebo, dict) else None,
                "incrementalRevenue": report_dict.get("incremental_revenue"),
                "incrementalGrossMargin": report_dict.get("incremental_gross_margin"),
                "surfaceRevenue": report_dict.get("surface_revenue"),
                "iromi": report_dict.get("iromi"),
                "evidenceLevel": report_dict.get("evidence_level"),
                "evidenceAssessable": report_dict.get("evidence_assessable"),
                "causalClaimAllowed": report_dict.get("causal_claim_allowed"),
                "recommendation": report_dict.get("recommendation"),
                "uncertaintyReasons": list(report_dict.get("uncertainty_reasons") or ()),
                "matchingBalance": report_dict.get("matching_balance"),
                "controlCandidates": list(report_dict.get("control_candidates") or ()),
                "matchedControls": list(report_dict.get("matched_controls") or ()),
                "sourceSnapshotIds": list(report_dict.get("source_snapshot_ids") or ()),
                "modelVersion": report_dict.get("model_version"),
                "featureVersion": report_dict.get("feature_version"),
                "policyVersion": report_dict.get("policy_version"),
                "generatedAt": report_dict.get("generated_at"),
            }
        )
    action["adlift"] = adlift_payload
    return action


def _closeout_gate(action: dict[str, Any]) -> dict[str, Any]:
    adlift = action.get("adlift")
    if isinstance(adlift, dict):
        if adlift.get("maturityStatus") != "MATURE" or adlift.get("observationMature") is False:
            return {
                "outcome": "PENDING",
                "canClose": False,
                "requiredAction": "CONTINUE_OBSERVATION",
                "reason": "觀察窗尚未成熟，無法判定成效，不可結案。",
            }
        if adlift.get("status") != "AVAILABLE":
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "尚未取得已保存的 AdLift 報表／工作收據，不可宣稱有效或結案。",
            }
        if int(adlift.get("effectiveControlCount") or 0) <= 0:
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "缺乏有效對照店，不得宣稱有效因果效果或直接結案。",
            }
        if adlift.get("uncertaintyReasons"):
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "對照情境存在未知事件不確定性，需補強證據，不可直接結案。",
            }
        if adlift.get("causalClaimAllowed") is False or adlift.get("outcomeQualified") is False:
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "因果可信度或結果資格不足（未達 L3 或有混雜事件），不可直接結案。",
            }
    outcome = _judge_effectiveness(
        status=action.get("status", "DRAFT") if _observation_window(action)["status"] == "MATURE" else "OBSERVING",
        observed_lift=action.get("observedLift"),
        target_lift=float(action.get("targetLift") or 0),
        evidence_level=action.get("evidenceLevel"),
    )
    if outcome == "EFFECTIVE":
        return {
            "outcome": outcome,
            "canClose": True,
            "requiredAction": "CLOSE",
            "reason": "達標且證據充足，可結案並回寫 Label Registry。",
        }
    if outcome == "INEFFECTIVE":
        return {
            "outcome": outcome,
            "canClose": False,
            "requiredAction": "ROLLBACK",
            "reason": "活動無效：必須先執行 rollback 或修正方案，無效活動不可直接結案。",
        }
    if outcome == "INCONCLUSIVE":
        return {
            "outcome": outcome,
            "canClose": False,
            "requiredAction": "STRENGTHEN_EVIDENCE",
            "reason": "未達標或證據不足，需補強對照組/延長觀察後再判定，不可直接結案。",
        }
    return {
        "outcome": outcome,
        "canClose": False,
        "requiredAction": "CONTINUE_OBSERVATION",
        "reason": "觀察窗尚未成熟，無法判定成效，不可結案。",
    }


# ---------------------------------------------------------------------------
# Seed data (mirrors growthViewModel.ts fixtures for deterministic API)
# ---------------------------------------------------------------------------

_SEED_FRESHNESS: dict[str, Any] = {
    "status": "FRESH",
    "updatedAt": "2026-07-09 14:20",
    "modelVersion": "growth-uplift-v1.4.0",
    "policyVersion": "growth-policy-2026.07",
    "featureSnapshotTime": "2026-07-09T06:00:00Z",
    "sourceSnapshotId": "snap-growth-20260709-0600",
}

_SEED_SEGMENTS: list[dict[str, Any]] = [
    {
        "id": "seg-metro-dinner",
        "name": "都會晚餐高潛力組",
        "definition": "六都 · 晚餐時段營收占比 > 45% · 近 8 週交易量成長",
        "storeCount": 42,
        "revenueShare": "31.4%",
        "trend": "up",
        "opportunity": "晚餐客單價仍低於同商圈基準，具備定價上調空間。",
        "dataStatus": "FRESH",
    },
    {
        "id": "seg-suburb-lunch",
        "name": "郊區午餐守成組",
        "definition": "非六都 · 午餐時段營收占比 > 50% · 交易量持平",
        "storeCount": 28,
        "revenueShare": "18.7%",
        "trend": "flat",
        "opportunity": "午餐主力商品需求彈性高，調價風險大，優先觀察。",
        "dataStatus": "FRESH",
    },
    {
        "id": "seg-latenight-delivery",
        "name": "宵夜外送流失組",
        "definition": "外送占比 > 60% · 近 12 週宵夜時段營收下滑",
        "storeCount": 17,
        "revenueShare": "9.2%",
        "trend": "down",
        "opportunity": "外送費結構偏高，可測試小幅下調搭配廣告增量。",
        "dataStatus": "LOW_CONFIDENCE",
    },
]

_SEED_RECOMMENDATIONS: list[dict[str, Any]] = [
    {
        "id": "rec-9001",
        "segmentId": "seg-metro-dinner",
        "title": "晚餐套餐 +3% 加權調價",
        "currentPrice": "現行 NT$ 168 / 198 / 238",
        "candidatePrice": "候選 NT$ 173 / 204 / 245",
        "expectedRevenueLift": 2.1,
        "expectedMarginLift": 2.8,
        "constraintStatus": "PASS",
        "constraintDetail": "硬限制通過；競品價差在政策範圍內。",
        "confidence": "medium",
        "decisionStatus": "SYSTEM_RECOMMENDED",
    },
    {
        "id": "rec-9002",
        "segmentId": "seg-latenight-delivery",
        "title": "宵夜外送費 -2% 試點",
        "currentPrice": "現行外送費 NT$ 39",
        "candidatePrice": "候選外送費 NT$ 38",
        "expectedRevenueLift": 0.8,
        "expectedMarginLift": 1.0,
        "constraintStatus": "SOFT_WARNING",
        "constraintDetail": "軟警告：可比樣本偏少，建議搭配對照組。",
        "confidence": "low",
        "decisionStatus": "SYSTEM_RECOMMENDED",
    },
    {
        "id": "rec-9003",
        "segmentId": "seg-suburb-lunch",
        "title": "午餐主力商品 +9% 調價",
        "currentPrice": "現行 NT$ 129 / 149",
        "candidatePrice": "候選 NT$ 141 / 163",
        "expectedRevenueLift": 1.1,
        "expectedMarginLift": 1.4,
        "constraintStatus": "HARD_CONSTRAINT_FAILED",
        "constraintDetail": "HARD_CONSTRAINT_FAILED：max_delta_pct 6%、競品價差超出政策上限。",
        "confidence": "low",
        "decisionStatus": "SYSTEM_RECOMMENDED",
    },
]

_SEED_ACTIONS: list[dict[str, Any]] = [
    {
        "id": "growth-7001",
        "name": "都會晚餐套餐調價活動",
        "segmentId": "seg-metro-dinner",
        "sourceRecommendationId": "rec-9001",
        "objective": "晚餐時段營收 P50 +2.0%，毛利不低於現況。",
        "status": "OUTCOME_READY",
        "observationWindow": "2026-06-20 ~ 2026-07-04（14 天）",
        "observationWindowDays": 14,
        "observationStartedAt": "2026-06-20T00:00:00+00:00",
        "observationEndsAt": "2026-07-04T00:00:00+00:00",
        "observationWindowFrozenDays": 14,
        "targetLift": 2.0,
        "observedLift": 2.6,
        "evidenceLevel": "L3",
        "rationale": "對照組配對通過 pre-trend 檢定；調價後晚餐營收顯著高於基準。",
        "rollbackPlan": "回復價目表 pb-2026.06.19，30 分鐘內生效，觀察 48 小時。",
        "growthOutcome": None,
        "createdAt": "2026-06-06T08:00:00Z",
        "updatedAt": "2026-07-04T06:10:00Z",
        "audit": {
            "decisionId": "dec-growth-7001",
            "correlationId": "corr-growth-7001",
            "modelVersion": "growth-uplift-v1.4.0",
            "policyVersion": "growth-policy-2026.07",
            "featureSnapshotTime": "2026-07-04T06:00:00Z",
        },
    },
    {
        "id": "growth-7002",
        "name": "宵夜外送費試點活動",
        "segmentId": "seg-latenight-delivery",
        "sourceRecommendationId": "rec-9002",
        "objective": "宵夜外送訂單量 P50 +3.0%，營收不低於現況。",
        "status": "OUTCOME_READY",
        "observationWindow": "2026-06-18 ~ 2026-07-02（14 天）",
        "observationWindowDays": 14,
        "observationStartedAt": "2026-06-18T00:00:00+00:00",
        "observationEndsAt": "2026-07-02T00:00:00+00:00",
        "observationWindowFrozenDays": 14,
        "targetLift": 3.0,
        "observedLift": -1.4,
        "evidenceLevel": "L2",
        "rationale": "下調外送費後訂單量未提升，宵夜營收較基準下滑。",
        "rollbackPlan": "回復外送費結構 fs-2026.06.17，先 canary 12 小時再全量。",
        "growthOutcome": None,
        "createdAt": "2026-06-04T08:00:00Z",
        "updatedAt": "2026-07-02T06:10:00Z",
        "audit": {
            "decisionId": "dec-growth-7002",
            "correlationId": "corr-growth-7002",
            "modelVersion": "growth-uplift-v1.4.0",
            "policyVersion": "growth-policy-2026.07",
            "featureSnapshotTime": "2026-07-02T06:00:00Z",
        },
    },
    {
        "id": "growth-7003",
        "name": "郊區午餐加價包觀察活動",
        "segmentId": "seg-suburb-lunch",
        "objective": "午餐加價包滲透率 P50 +1.5%，需求彈性可控。",
        "status": "OUTCOME_READY",
        "observationWindow": "2026-06-25 ~ 2026-07-09（14 天）",
        "observationWindowDays": 14,
        "observationStartedAt": "2026-06-25T00:00:00+00:00",
        "observationEndsAt": "2026-07-09T00:00:00+00:00",
        "observationWindowFrozenDays": 14,
        "targetLift": 1.5,
        "observedLift": 0.6,
        "evidenceLevel": "L1",
        "rationale": "觀察期營收微幅上升但未達標，對照組樣本不足以判定因果。",
        "rollbackPlan": "回復加價包設定 cfg-2026.06.24；維持既有午餐主力價。",
        "growthOutcome": None,
        "createdAt": "2026-06-11T08:00:00Z",
        "updatedAt": "2026-07-09T06:10:00Z",
        "audit": {
            "decisionId": "dec-growth-7003",
            "correlationId": "corr-growth-7003",
            "modelVersion": "growth-uplift-v1.4.0",
            "policyVersion": "growth-policy-2026.07",
            "featureSnapshotTime": "2026-07-09T06:00:00Z",
        },
    },
    {
        "id": "growth-7004",
        "name": "都會晚餐加點推薦活動",
        "segmentId": "seg-metro-dinner",
        "objective": "晚餐加點附加營收 P50 +2.5%。",
        "status": "OBSERVING",
        "observationWindow": "2026-07-05 ~ 2026-07-19（觀察中）",
        "observationWindowDays": 14,
        "observationStartedAt": "2026-07-05T00:00:00+00:00",
        "observationEndsAt": "2026-07-19T00:00:00+00:00",
        "observationWindowFrozenDays": 14,
        "targetLift": 2.5,
        "observedLift": None,
        "evidenceLevel": None,
        "rationale": "活動執行中，觀察窗尚未成熟，暫無成效判定。",
        "rollbackPlan": "停用加點推薦模組設定 cfg-2026.07.05。",
        "growthOutcome": None,
        "createdAt": "2026-07-05T08:00:00Z",
        "updatedAt": "2026-07-05T08:00:00Z",
        "audit": {
            "decisionId": "dec-growth-7004",
            "correlationId": "corr-growth-7004",
            "modelVersion": "growth-uplift-v1.4.0",
            "policyVersion": "growth-policy-2026.07",
            "featureSnapshotTime": "2026-07-09T06:00:00Z",
        },
    },
    {
        "id": "growth-7005",
        "name": "宵夜外送廣告增量草稿",
        "segmentId": "seg-latenight-delivery",
        "objective": "宵夜外送營收 P50 +2.0%，iROMI 為正。",
        "status": "DRAFT",
        "observationWindow": "尚未排程",
        "observationWindowDays": 14,
        "targetLift": 2.0,
        "observedLift": None,
        "evidenceLevel": None,
        "rationale": "草稿：待補齊對照組與 pre-trend 檢定後送審。",
        "rollbackPlan": "草稿階段無執行，無需 rollback。",
        "growthOutcome": None,
        "createdAt": "2026-07-09T10:00:00Z",
        "updatedAt": "2026-07-09T10:00:00Z",
        "audit": {
            "decisionId": "draft-growth-7005",
            "correlationId": "corr-growth-7005",
            "modelVersion": "growth-uplift-v1.4.0",
            "policyVersion": "growth-policy-2026.07",
            "featureSnapshotTime": "2026-07-09T06:00:00Z",
        },
    },
]


# Draft type (kind) and conflict-relevant fields per seed action.  These mirror
# the package 6 demo state so conflict detection and type filters have data.
_SEED_ACTION_META: dict[str, dict[str, Any]] = {
    "growth-7001": {"kind": "priceops", "store": "Oday 信義松仁店", "channel": "店內告示＋App 價格頁", "budget": 0},
    "growth-7002": {"kind": "priceops", "store": "Oday 板橋府中店", "channel": "店內告示", "budget": 0},
    "growth-7003": {"kind": "offpeak", "store": "Oday 中壢中原店", "channel": "LINE 推播", "budget": 12000},
    "growth-7004": {"kind": "offpeak", "store": "Oday 信義松仁店", "channel": "App 首頁", "budget": 8000},
    "growth-7005": {"kind": "winback", "store": "全品牌", "channel": "LINE 推播", "budget": 18000},
}


def _seed_state() -> dict[str, Any]:
    actions = _clone(_SEED_ACTIONS)
    for action in actions:
        meta = _SEED_ACTION_META.get(action["id"], {})
        action.setdefault("kind", meta.get("kind", "offpeak"))
        action.setdefault("store", meta.get("store", "全品牌"))
        action.setdefault("channel", meta.get("channel", "LINE 推播"))
        action.setdefault("budget", meta.get("budget", 0))
    return {
        "freshness": _clone(_SEED_FRESHNESS),
        "segments": _clone(_SEED_SEGMENTS),
        "recommendations": _clone(_SEED_RECOMMENDATIONS),
        "actions": actions,
        "approvals": [],
        "decisions": [],
        "auditEvents": [],
        "nextAuditOrdinal": 8001,
        "nextApprovalOrdinal": 501,
        "nextDecisionOrdinal": 9001,
        "idempotencyResults": {},
    }


def _empty_state() -> dict[str, Any]:
    return {
        "freshness": {
            "status": "UNAVAILABLE",
            "updatedAt": None,
            "modelVersion": "UNBOUND",
            "policyVersion": "UNBOUND",
            "featureSnapshotTime": None,
            "sourceSnapshotId": None,
        },
        "segments": [],
        "recommendations": [],
        "actions": [],
        "approvals": [],
        "decisions": [],
        "auditEvents": [],
        "nextAuditOrdinal": 1,
        "nextApprovalOrdinal": 1,
        "nextDecisionOrdinal": 1,
        "idempotencyResults": {},
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class GrowthService:
    """Application service for the Growth workspace.

    All state is held in a mutable in-memory dict that can be seeded
    deterministically for tests.  The service is designed to be shared
    as a singleton per router lifetime (same pattern as StoreOpsService).
    """

    def __init__(
        self,
        initial_state: dict[str, Any] | None = None,
        *,
        audit_log: InMemoryAuditLog | None = None,
        seed_fixtures: bool = True,
        priceops_repository: Any | None = None,
        tenant_id: str | None = None,
        require_canonical: bool = False,
        adlift_repository: Any | None = None,
        adlift_job_queue: Any | None = None,
        intervention_workflow: Any | None = None,
    ) -> None:
        self._seed_fixtures = seed_fixtures
        self._priceops_repository = priceops_repository
        self._tenant_id = tenant_id
        self._require_canonical = require_canonical
        self._adlift_repository = adlift_repository
        self._adlift_job_queue = adlift_job_queue
        self._intervention_workflow = intervention_workflow
        self._state = _clone(
            initial_state
            if initial_state is not None
            else _seed_state()
            if seed_fixtures
            else _empty_state()
        )
        self._audit_log = audit_log or InMemoryAuditLog()
        if self._require_canonical:
            self._refresh_canonical()

    def export_state(self) -> dict[str, Any]:
        return _clone(self._state)

    def _command_replay(
        self, *, operation: str, payload: dict[str, Any], actor_name: str,
        actor_role_id: str, tenant_id: str | None, idempotency_key: str | None,
    ) -> tuple[str | None, str, dict[str, Any] | None]:
        tenant = tenant_id or self._tenant_id
        if self._tenant_id and tenant != self._tenant_id:
            raise GrowthPolicyError("TENANT_SCOPE_DENIED")
        if not tenant and not self._seed_fixtures:
            raise GrowthPolicyError("TENANT_SCOPE_REQUIRED")
        if not actor_name or not actor_name.strip():
            raise GrowthPolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        try:
            request_sha = hashlib.sha256(json.dumps(
                {"operation": operation, "payload": payload, "actorRoleId": actor_role_id},
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest()
        except ValueError as exc:
            raise GrowthPolicyError("NON_FINITE_COMMAND_VALUE") from exc
        key = hashlib.sha256(json.dumps([tenant, actor_name, idempotency_key]).encode()).hexdigest() if idempotency_key else None
        cached = self._state.get("commandIdempotencyResults", {}).get(key) if key else None
        if cached is not None:
            if cached["requestSha256"] != request_sha:
                raise GrowthConflict("IDEMPOTENCY_CONFLICT")
            return key, request_sha, {**_clone(cached["response"]), "idempotentReplay": True}
        if idempotency_key in self._state["idempotencyResults"]:
            raise GrowthConflict("UNBOUND_LEGACY_REPLAY")
        return key, request_sha, None

    def _save_command_receipt(self, key: str | None, request_sha: str, response: dict[str, Any]) -> None:
        if key:
            self._state.setdefault("commandIdempotencyResults", {})[key] = {
                "requestSha256": request_sha, "response": _clone(response),
            }

    # ------------------------------------------------------------------
    # Read paths
    # ------------------------------------------------------------------

    def get_freshness(self) -> dict[str, Any]:
        if self._require_canonical:
            self._refresh_canonical()
        return _clone(self._state["freshness"])

    def list_segments(self, *, segment_id: str | None = None) -> list[dict[str, Any]]:
        if self._require_canonical:
            self._refresh_canonical()
        segments = self._state["segments"]
        if segment_id:
            return _clone([s for s in segments if s["id"] == segment_id])
        return _clone(segments)

    def list_recommendations(
        self,
        *,
        segment_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._require_canonical:
            self._refresh_canonical()
        recs = self._state["recommendations"]
        if segment_id:
            recs = [r for r in recs if r["segmentId"] == segment_id]
        return _clone(recs)

    def _enrich_action(
        self,
        action: dict[str, Any],
        adlift_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ctx = adlift_context or {}
        enrich_action_with_adlift(
            action,
            adlift_repository=ctx.get("adlift_repository") or self._adlift_repository,
            job_queue=ctx.get("job_queue") or self._adlift_job_queue,
            intervention_workflow=ctx.get("intervention_workflow") or self._intervention_workflow,
            principal=ctx.get("principal"),
            tenant_id=ctx.get("tenant_id") or self._tenant_id,
            correlation_id=str(ctx.get("correlation_id") or ""),
        )
        action["observation"] = _observation_window(action)
        action["closeoutGate"] = _closeout_gate(action)
        return action

    def list_actions(
        self,
        *,
        segment_id: str | None = None,
        status: str | None = None,
        adlift_context: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if self._require_canonical:
            self._refresh_canonical()
        actions = self._state["actions"]
        if segment_id:
            actions = [a for a in actions if a["segmentId"] == segment_id]
        if status:
            actions = [a for a in actions if a["status"] == status]
        return [self._enrich_action(_clone(action), adlift_context) for action in actions]

    def get_action(
        self,
        action_id: str,
        *,
        adlift_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        action = self._find_action(action_id)
        return self._enrich_action(_clone(action), adlift_context)

    def get_summary(self) -> dict[str, Any]:
        if self._require_canonical:
            self._refresh_canonical()
        actions = self._state["actions"]
        segments = self._state["segments"]
        active_count = sum(1 for a in actions if a.get("status") in _ACTIVE_STATUSES)
        effective_count = sum(1 for a in actions if _closeout_gate(a)["outcome"] == "EFFECTIVE")
        blocked_closeout_count = sum(
            1
            for a in actions
            if a.get("status") == "OUTCOME_READY"
            and not _closeout_gate(a)["canClose"]
        )
        return {
            "segmentCount": len(segments),
            "activeCount": active_count,
            "effectiveCount": effective_count,
            "blockedCloseoutCount": blocked_closeout_count,
        }

    # ------------------------------------------------------------------
    # Write paths — three creation entry points
    # ------------------------------------------------------------------

    def create_action(
        self,
        *,
        name: str,
        segment_id: str,
        objective: str,
        target_lift: float,
        kind: str = "offpeak",
        observation_window_days: int = 14,
        observation_window: str | None = None,
        store: str = "全品牌",
        channel: str = "LINE 推播",
        budget: float = 0,
        rationale: str = "",
        rollback_plan: str = "",
        source_recommendation_id: str | None = None,
        campaign_id: str | None = None,
        adlift_job_id: str | None = None,
        intervention_id: str | None = None,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Create a Growth Action draft.

        Entry points (three create-entry cards, package 6):
          1. Off-peak promotion  (kind="offpeak")
          2. Member winback      (kind="winback")
          3. PriceOps test       (kind="priceops")

        The draft ``kind`` is persisted so each entry card round-trips its own
        draft type.  A ``source_recommendation_id`` may additionally seed a
        draft from a PriceOps recommendation row.

        Raises GrowthPolicyError when the seeding recommendation has
        HARD_CONSTRAINT_FAILED — callers must resolve the constraint first.
        """
        draft_kind = kind if kind in _DRAFT_TYPES else "offpeak"

        # Conflict gate — block drafts seeded from hard-constrained recs
        if source_recommendation_id:
            rec = self._find_recommendation(source_recommendation_id)
            if rec.get("constraintStatus") == "HARD_CONSTRAINT_FAILED":
                raise GrowthPolicyError(
                    f"recommendation {source_recommendation_id} has HARD_CONSTRAINT_FAILED; "
                    "resolve the constraint before creating a draft"
                )

        # Validate segment exists
        self._find_segment(segment_id)
        norm_campaign_id = _normalize_optional_id(campaign_id)
        norm_adlift_job_id = _normalize_optional_id(adlift_job_id)
        norm_intervention_id = _normalize_optional_id(intervention_id)
        replay_payload: dict[str, Any] = {
            "name": name, "segmentId": segment_id, "objective": objective,
            "targetLift": target_lift, "kind": draft_kind,
            "observationWindowDays": observation_window_days,
            "observationWindow": observation_window, "store": store, "channel": channel,
            "budget": budget, "rationale": rationale, "rollbackPlan": rollback_plan,
            "sourceRecommendationId": source_recommendation_id,
        }
        if norm_campaign_id is not None or norm_adlift_job_id is not None or norm_intervention_id is not None:
            replay_payload["campaignId"] = norm_campaign_id
            replay_payload["adliftJobId"] = norm_adlift_job_id
            replay_payload["interventionId"] = norm_intervention_id
        replay_key, request_sha, cached = self._command_replay(
            operation="create_action", actor_name=actor_name, actor_role_id=actor_role_id,
            tenant_id=tenant_id, idempotency_key=idempotency_key,
            payload=replay_payload,
        )
        if cached is not None:
            self._find_action(cached["id"])
            return cached

        action_id = _new_action_id()
        now = _now_iso()
        new_action: dict[str, Any] = {
            "id": action_id,
            "name": name,
            "kind": draft_kind,
            "segmentId": segment_id,
            "sourceRecommendationId": source_recommendation_id,
            "campaignId": norm_campaign_id,
            "adliftJobId": norm_adlift_job_id,
            "interventionId": norm_intervention_id,
            "objective": objective,
            "status": "DRAFT",
            "observationWindow": observation_window or "尚未排程",
            "observationWindowDays": observation_window_days,
            "store": store,
            "channel": channel,
            "budget": budget,
            "targetLift": target_lift,
            "observedLift": None,
            "evidenceLevel": None,
            "rationale": rationale,
            "rollbackPlan": rollback_plan,
            "growthOutcome": None,
            "approvalId": None,
            "createdAt": now,
            "updatedAt": now,
            "audit": {
                "decisionId": f"draft-{action_id}",
                "correlationId": correlation_id,
                "modelVersion": self._state["freshness"]["modelVersion"],
                "policyVersion": self._state["freshness"]["policyVersion"],
                "featureSnapshotTime": self._state["freshness"]["featureSnapshotTime"],
            },
        }
        new_action["audit"]["sourceSnapshotIds"] = self._action_source_snapshot_ids(new_action)
        self._state["actions"].append(new_action)

        audit = self._append_audit_event(
            action="growth.action.created",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="workflow",
            message=f"Growth Action {action_id} created as DRAFT ({draft_kind}).",
            metadata={
                "actionId": action_id,
                "kind": draft_kind,
                "segmentId": segment_id,
                "sourceRecommendationId": source_recommendation_id,
                "campaignId": norm_campaign_id,
                "adliftJobId": norm_adlift_job_id,
                "interventionId": norm_intervention_id,
                "idempotencyKey": idempotency_key,
            },
        )
        self._record_shared_audit(
            event_type="operator.growth.action.created",
            actor=actor_name,
            action="create_action",
            resource=f"operator/growth/actions/{action_id}",
            outcome="accepted",
            correlation_id=correlation_id,
            metadata=audit["metadata"],
        )

        result: dict[str, Any] = {
            "id": action_id,
            "status": "DRAFT",
            "kind": draft_kind,
            "name": name,
            "campaignId": norm_campaign_id,
            "adliftJobId": norm_adlift_job_id,
            "interventionId": norm_intervention_id,
            "correlation_id": correlation_id,
            "audit": _clone(new_action["audit"]),
            "idempotentReplay": False,
        }
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    # ------------------------------------------------------------------
    # Conflict gate — server-side checks (overlap / PriceOps / budget /
    # fatigue / approval).  Mirrors package 6 gwBuilderChecks so the builder's
    # step 4 blocks submit when a hard conflict exists.
    # ------------------------------------------------------------------

    def check_conflicts(
        self,
        *,
        kind: str = "offpeak",
        store: str = "全品牌",
        observation_window: str = "",
        channel: str = "LINE 推播",
        budget: float = 0,
        exclude_action_id: str | None = None,
    ) -> dict[str, Any]:
        """Run the five Growth conflict checks for a draft payload.

        Returns ``{"checks": [...], "blocked": bool, "reasons": [...]}``.
        A check ``level`` is one of ok | warn | fail.  ``blocked`` is True when
        any check is ``fail`` — the builder must not submit a blocked draft.
        """
        actives = [
            a
            for a in self._state["actions"]
            if a.get("status") in _CONFLICT_ACTIVE_STATUSES
            and a.get("id") != exclude_action_id
        ]

        def _store_overlap(a: str, b: str) -> bool:
            if not a or not b:
                return False
            if "全品牌" in a or "全品牌" in b:
                return True
            return a == b

        # 1. Overlap with another active promotion on the same store + window.
        same_store = [a for a in actives if _store_overlap(store, a.get("store", ""))]
        hard_overlap = next(
            (a for a in same_store if observation_window and a.get("observationWindow") == observation_window),
            None,
        )
        if hard_overlap is not None:
            overlap_check = {
                "id": "overlap",
                "label": "與其他促銷重疊",
                "level": "fail",
                "note": f"同門市同時窗已有進行中活動 {hard_overlap['id']} — 需先錯開時段或結束該活動",
            }
        elif same_store:
            overlap_check = {
                "id": "overlap",
                "label": "與其他促銷重疊",
                "level": "warn",
                "note": f"同門市有 {same_store[0]['id']} 進行中 — 建議錯開時段",
            }
        else:
            overlap_check = {
                "id": "overlap",
                "label": "與其他促銷重疊",
                "level": "ok",
                "note": "無重疊促銷",
            }

        # 2. Conflict with an active PriceOps test on the same store.
        price_clash = next(
            (
                a
                for a in actives
                if a.get("kind") == "priceops" and _store_overlap(store, a.get("store", ""))
            ),
            None,
        )
        priceops_check = {
            "id": "priceops",
            "label": "與 PriceOps 衝突",
            "level": "warn" if price_clash else "ok",
            "note": (
                f"同門市有 {price_clash['id']} PriceOps 進行中 — 建議錯開時段"
                if price_clash
                else "無進行中 PriceOps 衝突"
            ),
        }

        # 3. Budget ceiling — over the single-campaign limit needs 2nd approval.
        over_budget = float(budget or 0) > _BUDGET_SECOND_APPROVAL_CEILING
        budget_check = {
            "id": "budget",
            "label": "預算檢查",
            "level": "warn" if over_budget else "ok",
            "note": (
                f"超出單檔上限 NT${_BUDGET_SECOND_APPROVAL_CEILING:,} — 需二階核准"
                if over_budget
                else f"預算 NT${float(budget or 0):,.0f} 於權限內"
            ),
        }

        # 4. Member fatigue — recent LINE push on an overlapping store.
        line_busy = "LINE" in (channel or "") and any(
            "LINE" in a.get("channel", "") and _store_overlap(store, a.get("store", ""))
            for a in actives
        )
        fatigue_check = {
            "id": "fatigue",
            "label": "會員打擾頻率",
            "level": "warn" if line_busy else "ok",
            "note": (
                "30 天內已有其他 LINE 推播鎖定相近客群 — 注意打擾"
                if line_busy
                else "推播頻率於規範內（30 天 ≤ 2 次）"
            ),
        }

        # 5. Approval — Growth activities are always approval-gated; PriceOps
        #    additionally requires a rollback condition.
        approval_check = {
            "id": "approval",
            "label": "主管核准",
            "level": "warn" if kind == "priceops" else "ok",
            "note": (
                "PriceOps 測試一律需營運主管核准＋回滾條件"
                if kind == "priceops"
                else "送出後需營運主管核准（Growth 活動一律核准制）"
            ),
        }

        checks = [overlap_check, priceops_check, budget_check, fatigue_check, approval_check]
        blocked = any(c["level"] == "fail" for c in checks)
        reasons = [c["note"] for c in checks if c["level"] == "fail"]
        return {"checks": checks, "blocked": blocked, "reasons": reasons}

    # ------------------------------------------------------------------
    # Write path — submit for approval (creates a Govern approval item)
    # ------------------------------------------------------------------

    def submit_for_approval(
        self,
        *,
        action_id: str,
        actor_role_id: str = "growthLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Submit a DRAFT Growth Action for approval.

        Runs the conflict gate first: a blocked (``fail``) draft raises
        GrowthPolicyError carrying the actionable server reasons.  On success a
        Govern approval item (``module="Growth"``) is created and the action
        advances to PENDING_APPROVAL.
        """
        action = self._find_action(action_id)
        replay_key, request_sha, cached = self._command_replay(
            operation="submit_for_approval", payload={"actionId": action_id}, actor_name=actor_name,
            actor_role_id=actor_role_id, tenant_id=tenant_id, idempotency_key=idempotency_key,
        )
        if cached is not None:
            return cached
        if action["status"] != "DRAFT":
            raise GrowthConflict(
                f"only DRAFT actions can be submitted for approval; "
                f"{action_id} is {action['status']}"
            )

        gate = self.check_conflicts(
            kind=action.get("kind", "offpeak"),
            store=action.get("store", "全品牌"),
            observation_window=action.get("observationWindow", ""),
            channel=action.get("channel", "LINE 推播"),
            budget=action.get("budget", 0),
            exclude_action_id=action_id,
        )
        if gate["blocked"]:
            raise GrowthPolicyError(
                "submit blocked by conflict gate: " + "；".join(gate["reasons"])
            )

        approval_id = f"APR-{self._state['nextApprovalOrdinal']}"
        self._state["nextApprovalOrdinal"] += 1
        now = _now_iso()
        risk = "高" if any(c["level"] == "warn" for c in gate["checks"]) else "低"
        approval = {
            "id": approval_id,
            "module": "Growth",
            "kind": "growth",
            "ref": action_id,
            "title": f"活動核准：{action['name']}",
            "requester": actor_name,
            "approver": "營運主管",
            "risk": risk,
            "status": "pending",
            "evidence": [
                f"受眾快照：{action.get('segmentId')}",
                f"預算試算：NT${float(action.get('budget') or 0):,.0f}",
                f"時窗：{action.get('observationWindow')}",
                "衝突檢查：" + ("通過" if risk == "低" else "有警示，已記錄"),
            ],
            "conflictChecks": gate["checks"],
            "reason": "",
            "decidedBy": "",
            "decidedAt": "",
            "createdAt": now,
            "correlationId": correlation_id,
        }
        self._state["approvals"].insert(0, approval)

        action["status"] = "PENDING_APPROVAL"
        action["approvalId"] = approval_id
        action["updatedAt"] = now

        audit = self._append_audit_event(
            action="growth.action.submitted",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="workflow",
            message=f"Growth Action {action_id} submitted for approval → {approval_id}.",
            metadata={
                "actionId": action_id,
                "approvalId": approval_id,
                "status": "PENDING_APPROVAL",
                "idempotencyKey": idempotency_key,
            },
        )
        self._record_shared_audit(
            event_type="operator.growth.action.submitted",
            actor=actor_name,
            action="submit_for_approval",
            resource=f"operator/growth/actions/{action_id}",
            outcome="accepted",
            correlation_id=correlation_id,
            metadata=audit["metadata"],
        )

        result = {
            "id": action_id,
            "status": "PENDING_APPROVAL",
            "approval": _clone(approval),
            "correlation_id": correlation_id,
            "idempotentReplay": False,
        }
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    def list_approvals(self) -> list[dict[str, Any]]:
        """Return the Govern approval items created from Growth submissions."""
        return _clone(self._state["approvals"])

    def resolve_approval(
        self,
        *,
        approval_id: str,
        decision: str,
        reason: str = "",
        actor_role_id: str = "opsLead",
        actor_name: str = "營運主管",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Record an approval decision and advance the linked Growth state.

        ``decision`` is "approved" or "rejected".  An approval advances the
        action to APPROVED; a rejection returns it to DRAFT for revision.  Both
        write a Decision Log entry and an Audit Trail event.
        """
        normalized = decision.lower()
        if normalized not in {"approved", "rejected"}:
            raise GrowthConflict(
                f"approval decision must be 'approved' or 'rejected'; got {decision!r}"
            )

        approval = self._find_approval(approval_id)
        action = self._find_action(approval["ref"])
        replay_key, request_sha, cached = self._command_replay(
            operation="resolve_approval", payload={"approvalId": approval_id, "actionId": action["id"], "decision": normalized, "reason": reason},
            actor_name=actor_name, actor_role_id=actor_role_id, tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if cached is not None:
            return cached
        if approval["status"] != "pending":
            raise GrowthConflict(
                f"approval {approval_id} already decided: {approval['status']}"
            )

        if action["status"] != "PENDING_APPROVAL":
            raise GrowthConflict("linked action is not PENDING_APPROVAL")

        decision_provenance = self._decision_source_provenance(action)
        now = _now_iso()
        approval["status"] = normalized
        approval["reason"] = reason
        approval["decidedBy"] = actor_name
        approval["decidedAt"] = now

        new_status = "APPROVED" if normalized == "approved" else "DRAFT"
        action["status"] = new_status
        action["updatedAt"] = now
        if normalized == "rejected":
            action["approvalId"] = None

        decision_entry = self._append_decision_log(
            module="Growth",
            ref=action["id"],
            title=action["name"],
            recommendation="送主管核准",
            verdict="核准" if normalized == "approved" else "駁回",
            reason=reason or ("核准通過" if normalized == "approved" else "退回修改"),
            actor_name=actor_name,
            approval_id=approval_id,
            source_provenance=decision_provenance,
        )

        audit = self._append_audit_event(
            action=f"growth.approval.{normalized}",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="Decision log",
            message=f"Approval {approval_id} {normalized}; {action['id']} → {new_status}.",
            metadata={
                "approvalId": approval_id,
                "actionId": action["id"],
                "decision": normalized,
                "newStatus": new_status,
                "decisionId": decision_entry["id"],
                "idempotencyKey": idempotency_key,
            },
        )
        self._record_shared_audit(
            event_type="operator.growth.approval.decision",
            actor=actor_name,
            action="resolve_approval",
            resource=f"operator/growth/approvals/{approval_id}",
            outcome=normalized,
            correlation_id=correlation_id,
            metadata=audit["metadata"],
        )

        result = {
            "id": approval_id,
            "status": normalized,
            "actionId": action["id"],
            "growthStatus": new_status,
            "decision": _clone(decision_entry),
            "correlation_id": correlation_id,
            "idempotentReplay": False,
        }
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    def list_decisions(self) -> list[dict[str, Any]]:
        """Return the Growth Decision Log entries."""
        return _clone(self._state["decisions"])

    # ------------------------------------------------------------------
    # Write path — lifecycle transition
    # ------------------------------------------------------------------

    def transition_action(
        self,
        *,
        action_id: str,
        target_status: str,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Advance a Growth Action through its lifecycle."""
        action = self._find_action(action_id)
        replay_key, request_sha, cached = self._command_replay(
            operation="transition_action", payload={"actionId": action_id, "targetStatus": target_status},
            actor_name=actor_name, actor_role_id=actor_role_id, tenant_id=tenant_id,
            idempotency_key=idempotency_key,
        )
        if cached is not None:
            return cached
        current_status = action["status"]
        allowed = _LIFECYCLE_TRANSITIONS.get(current_status, set())
        if target_status not in allowed:
            raise GrowthConflict(
                f"cannot transition {action_id} from {current_status} to {target_status}; "
                f"allowed: {', '.join(sorted(allowed)) or 'none'}"
            )
        if target_status == "CLOSED":
            gate = _closeout_gate(action)
            if not gate["canClose"]:
                raise GrowthCloseoutGateError(
                    f"closeout blocked for {action_id}: {gate['reason']}"
                )

        # Decision/outcome writes must create their own linked records. The
        # generic execution endpoint cannot bypass those command boundaries.
        if target_status in {"PENDING_APPROVAL", "APPROVED", "DRAFT"}:
            raise GrowthPolicyError("APPROVAL_WORKFLOW_REQUIRED")
        if target_status in {"CLOSED", "INEFFECTIVE"}:
            raise GrowthPolicyError("OUTCOME_WORKFLOW_REQUIRED")

        if target_status == "OUTCOME_READY" and _observation_window(action)["status"] != "MATURE":
            raise GrowthConflict("OBSERVATION_WINDOW_NOT_MATURE")
        now = _now_iso()
        if target_status in {"RUNNING", "EXECUTED"}:
            days = action.get("observationWindowDays")
            if type(days) is not int or not 1 <= days <= 365:
                raise GrowthPolicyError("VALID_OBSERVATION_WINDOW_REQUIRED")
            start = datetime.fromisoformat(now.replace("Z", "+00:00"))
            action["executedAt"] = now
            action["observationStartedAt"] = now
            action["observationEndsAt"] = (start + timedelta(days=days)).isoformat()
            action["observationWindowFrozenDays"] = days
        action["status"] = target_status
        action["updatedAt"] = now

        audit = self._append_audit_event(
            action=f"growth.action.{target_status.lower()}",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="workflow",
            message=f"Growth Action {action_id} transitioned {current_status} → {target_status}.",
            metadata={
                "actionId": action_id,
                "previousStatus": current_status,
                "status": target_status,
                "idempotencyKey": idempotency_key,
            },
        )
        self._record_shared_audit(
            event_type="operator.growth.action.transition",
            actor=actor_name,
            action="transition_action",
            resource=f"operator/growth/actions/{action_id}",
            outcome="accepted",
            correlation_id=correlation_id,
            metadata=audit["metadata"],
        )

        result = {
            "id": action_id,
            "status": target_status,
            "previousStatus": current_status,
            "correlation_id": correlation_id,
            "auditEvent": _clone(audit),
            "idempotentReplay": False,
        }
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    # ------------------------------------------------------------------
    # Write path — effectiveness outcome writeback
    # ------------------------------------------------------------------

    def write_outcome(
        self,
        *,
        action_id: str,
        outcome: str,
        required_action: str,
        observed_lift: float | None = None,
        evidence_level: EvidenceLevel | str | None = None,
        rationale: str = "",
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
        adlift_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write effectiveness verdict back to a Growth Action.

        This endpoint accepts OUTCOME_READY actions.  If outcome==EFFECTIVE
        and required_action==CLOSE, the action moves to CLOSED — but only
        when the derived gate also confirms canClose=True.
        """
        action = self._find_action(action_id)
        tenant = tenant_id or self._tenant_id
        if self._tenant_id and tenant != self._tenant_id:
            raise GrowthPolicyError("TENANT_SCOPE_DENIED")
        if not tenant and not self._seed_fixtures:
            raise GrowthPolicyError("TENANT_SCOPE_REQUIRED")
        if not actor_name or not actor_name.strip():
            raise GrowthPolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        rationale = rationale.strip()
        request_sha = hashlib.sha256(json.dumps({
            "action_id": action_id, "outcome": outcome, "required_action": required_action,
            "observed_lift": observed_lift, "evidence_level": evidence_level,
            "rationale": rationale,
        }, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        receipts = self._state.get("outcomeIdempotencyResults", {})
        replay_key = hashlib.sha256(json.dumps([tenant, actor_name, idempotency_key]).encode()).hexdigest() if idempotency_key else None
        if replay_key and replay_key in receipts:
            cached = receipts[replay_key]
            if cached["requestSha256"] != request_sha:
                raise GrowthConflict("IDEMPOTENCY_CONFLICT")
            return {**_clone(cached["response"]), "idempotentReplay": True}
        if idempotency_key in self._state["idempotencyResults"]:
            raise GrowthConflict("UNBOUND_LEGACY_REPLAY")
        if not rationale:
            raise GrowthPolicyError("outcome rationale is required")
        if action["status"] not in _OUTCOME_STAGES:
            raise GrowthConflict(
                f"outcome writeback is only valid for OUTCOME_READY or CLOSED actions; "
                f"current status: {action['status']}"
            )

        if _observation_window(action)["status"] != "MATURE":
            raise GrowthConflict("OBSERVATION_WINDOW_NOT_MATURE")

        # The write boundary for this action's evidence claim. An unrecognised
        # rung is refused here rather than stored, and omitting the field leaves
        # the existing claim alone instead of overwriting it with a default.
        rated_evidence_level = coerce_evidence_level(evidence_level, field="evidenceLevel")
        decision_provenance = self._decision_source_provenance(action)

        if observed_lift is not None:
            action["observedLift"] = observed_lift
        if rated_evidence_level is not None:
            action["evidenceLevel"] = rated_evidence_level.value
        if rationale:
            action["rationale"] = rationale
        action["growthOutcome"] = outcome

        derived = _closeout_gate(self._enrich_action(_clone(action), adlift_context))
        if outcome == "EFFECTIVE" and required_action == "CLOSE" and derived["canClose"]:
            action["status"] = "CLOSED"
        elif outcome == "INEFFECTIVE":
            # Ineffective, matured actions are marked INEFFECTIVE (revise/rollback
            # branch); they cannot be closed directly.
            if action["status"] == "OUTCOME_READY":
                action["status"] = "INEFFECTIVE"
        action["updatedAt"] = _now_iso()

        # Every outcome verdict (effective / ineffective / inconclusive) is
        # persisted to the Decision Log in addition to the Audit Trail.
        _verdict_label = {
            "EFFECTIVE": "判定有效",
            "INEFFECTIVE": "判定無效",
            "INCONCLUSIVE": "判定待判定",
            "PENDING": "觀察中",
        }.get(outcome, outcome)
        decision_entry = self._append_decision_log(
            module="Growth",
            ref=action_id,
            title=action["name"],
            recommendation="成效判斷",
            verdict=_verdict_label,
            reason=rationale,
            actor_name=actor_name,
            approval_id=action.get("approvalId"),
            source_provenance=decision_provenance,
        )

        audit = self._append_audit_event(
            action="growth.action.outcome",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="workflow",
            message=f"Growth Action {action_id} outcome recorded: {outcome}.",
            metadata={
                "actionId": action_id,
                "outcome": outcome,
                "requiredAction": required_action,
                "observedLift": observed_lift,
                "evidenceLevel": (
                    rated_evidence_level.value if rated_evidence_level is not None else None
                ),
                "newStatus": action["status"],
                "idempotencyKey": idempotency_key,
            },
        )
        self._record_shared_audit(
            event_type="operator.growth.action.outcome",
            actor=actor_name,
            action="write_outcome",
            resource=f"operator/growth/actions/{action_id}/outcome",
            outcome="accepted",
            correlation_id=correlation_id,
            metadata=audit["metadata"],
        )

        result = {
            "id": action_id,
            "growth_outcome": outcome,
            "status": action["status"],
            "closeoutGate": derived,
            "decision": _clone(decision_entry),
            "correlation_id": correlation_id,
            "auditEvent": _clone(audit),
            "idempotentReplay": False,
        }
        if idempotency_key:
            self._state.setdefault("outcomeIdempotencyResults", {})[replay_key] = {"requestSha256": request_sha, "response": _clone(result)}
        return result

    # ------------------------------------------------------------------
    # Reset (for tests)
    # ------------------------------------------------------------------

    def reset_to_seed(self) -> None:
        if self._require_canonical:
            self._state = _empty_state()
            self._refresh_canonical()
            return
        self._state = (
            _seed_state() if self._seed_fixtures else _empty_state()
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _refresh_canonical(self) -> None:
        if self._priceops_repository is None or not self._tenant_id:
            raise GrowthPolicyError(
                "canonical PriceOps repository and tenant scope are required"
            )
        plans = [
            plan
            for plan in self._priceops_repository.list_plans()
            if plan.tenant_id == self._tenant_id
        ]
        segments: list[dict[str, Any]] = []
        recommendations: list[dict[str, Any]] = []
        timestamps: list[datetime] = []
        solver_versions: set[str] = set()
        policy_versions: set[str] = set()
        source_ids: set[str] = set()
        for plan in plans:
            timestamps.append(plan.created_at)
            optimization = self._priceops_repository.get_optimization(plan.plan_id)
            evaluation = self._priceops_repository.get_evaluation(plan.plan_id)
            approvals = self._priceops_repository.list_approvals(plan.plan_id)
            if optimization is not None:
                timestamps.append(optimization.optimized_at)
                solver_versions.add(optimization.solver_version)
            for approval in approvals:
                timestamps.append(approval.approved_at)
                policy_versions.add(approval.policy_version)
            optimization_by_item = {
                item.item_id: item
                for item in (optimization.items if optimization is not None else ())
            }
            for item in plan.items:
                segment_id = f"priceops:{plan.plan_id}:{item.item_id}"
                source_ids.add(plan.plan_id)
                segments.append(
                    {
                        "id": segment_id,
                        "name": f"{item.store_id} / {item.machine_type}",
                        "storeId": item.store_id,
                        "machineType": item.machine_type,
                        "planId": plan.plan_id,
                        "planStatus": plan.status.value,
                        "baselineDemand": item.baseline_demand,
                        "elasticity": item.elasticity.to_dict(),
                        "evaluation": (
                            evaluation.to_dict()
                            if evaluation is not None
                            else None
                        ),
                        "source": "priceops",
                    }
                )
                optimized = optimization_by_item.get(item.item_id)
                if optimized is None:
                    continue
                result = optimized.result
                recommendations.append(
                    {
                        "id": f"priceops-rec:{plan.plan_id}:{item.item_id}",
                        "segmentId": segment_id,
                        "planId": plan.plan_id,
                        "itemId": item.item_id,
                        "storeId": item.store_id,
                        "machineType": item.machine_type,
                        "currentPrice": result.current_price,
                        "recommendedPrice": result.recommended_price,
                        "expectedIncrementalGrossMargin": (
                            result.incremental_gross_margin
                        ),
                        "expectedDemandChange": result.expected_demand_change,
                        "riskLevel": result.risk_level,
                        "constraintStatus": (
                            "HARD_CONSTRAINT_FAILED"
                            if result.infeasible
                            else "SAFE"
                        ),
                        "bindingConstraints": list(result.binding_constraints),
                        "requiresApproval": result.requires_approval,
                        "solverStatus": result.solver_status,
                        "solverVersion": result.solver_version,
                        "optimizedAt": optimization.optimized_at.isoformat(),
                        "source": "priceops",
                    }
                )
        self._state["segments"] = segments
        self._state["recommendations"] = recommendations
        latest = max(timestamps).isoformat() if timestamps else None
        self._state["freshness"] = {
            "status": "LIVE" if plans else "EMPTY",
            "updatedAt": latest,
            "modelVersion": None,
            "policyVersion": sorted(policy_versions),
            "featureSnapshotTime": latest,
            "sourceSnapshotId": sorted(source_ids),
            "solverVersions": sorted(solver_versions),
            "planCount": len(plans),
        }

    def _find_segment(self, segment_id: str) -> dict[str, Any]:
        for segment in self._state["segments"]:
            if segment["id"] == segment_id:
                return segment
        raise GrowthNotFound(f"segment {segment_id!r} not found")

    def _find_recommendation(self, rec_id: str) -> dict[str, Any]:
        for rec in self._state["recommendations"]:
            if rec["id"] == rec_id:
                return rec
        raise GrowthNotFound(f"recommendation {rec_id!r} not found")

    def _find_action(self, action_id: str) -> dict[str, Any]:
        for action in self._state["actions"]:
            if action["id"] == action_id:
                return action
        raise GrowthNotFound(f"growth action {action_id!r} not found")

    def _find_approval(self, approval_id: str) -> dict[str, Any]:
        for approval in self._state["approvals"]:
            if approval["id"] == approval_id:
                return approval
        raise GrowthNotFound(f"growth approval {approval_id!r} not found")

    def _action_source_snapshot_ids(self, action: dict[str, Any]) -> list[str] | None:
        """Capture this canonical item's existing references at action CREATE.

        A plan is updateable; a later read of the same item must not rebind the
        action's input. This server-owned metadata is never accepted from body.
        """
        if not self._require_canonical or self._priceops_repository is None:
            return None
        segment = next((row for row in self._state["segments"]
                        if row.get("id") == action.get("segmentId")), None)
        if segment is None or not isinstance(segment.get("planId"), str):
            return None
        plan = self._priceops_repository.get_plan(segment["planId"])
        if plan is None or plan.tenant_id != self._tenant_id:
            return None
        item = next((row for row in plan.items
                     if action.get("segmentId") == f"priceops:{plan.plan_id}:{row.item_id}"
                     and row.store_id == segment.get("storeId")
                     and row.machine_type == segment.get("machineType")), None)
        if item is None:
            return None
        recommendation_id = action.get("sourceRecommendationId")
        if recommendation_id is not None and recommendation_id != f"priceops-rec:{plan.plan_id}:{item.item_id}":
            return None
        ids = item.source_snapshot_ids
        if not isinstance(ids, (list, tuple)) or not ids or not all(isinstance(value, str) and value.strip() for value in ids):
            return None
        return list(ids)

    def _decision_source_provenance(self, action: dict[str, Any]) -> dict[str, Any]:
        """Freeze only the action's captured input, never a current plan read.

        PriceElasticityEstimate.model_version has an engineering default; no
        verified model-owner port is available here, so modelVersion is unknown.
        """
        audit = action.get("audit")
        ids = audit.get("sourceSnapshotIds") if isinstance(audit, dict) else None
        snapshots = (list(ids) if isinstance(ids, (list, tuple)) and ids
                     and all(isinstance(value, str) and value.strip() for value in ids)
                     else None)
        return {"modelVersion": None, "sourceSnapshotIds": snapshots}

    def _append_decision_log(
        self,
        *,
        module: str,
        ref: str,
        title: str,
        recommendation: str,
        verdict: str,
        reason: str,
        actor_name: str | None = None,
        approval_id: str | None = None,
        source_provenance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ordinal = self._state.get("nextDecisionOrdinal", 9001)
        entry: dict[str, Any] = {
            "id": f"DEC-{ordinal}",
            "ordinal": ordinal,
            "occurredAt": _now_iso(),
            "module": module,
            "ref": ref,
            "title": title,
            "recommendation": recommendation,
            "verdict": verdict,
            "reason": reason,
            "decidedBy": actor_name,
            "approvalId": approval_id,
            **_clone(source_provenance or {"modelVersion": None, "sourceSnapshotIds": None}),
        }
        self._state.setdefault("decisions", []).insert(0, entry)
        self._state["nextDecisionOrdinal"] = ordinal + 1
        return entry

    def _append_audit_event(
        self,
        *,
        action: str,
        actor_role_id: str,
        actor_name: str,
        category: str,
        message: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        ordinal = self._state.get("nextAuditOrdinal", 8001)
        event: dict[str, Any] = {
            "id": _new_audit_id("GRW"),
            "ordinal": ordinal,
            "occurredAt": _now_iso(),
            "actorRoleId": actor_role_id,
            "actorName": actor_name,
            "category": category,
            "action": action,
            "message": message,
            "metadata": metadata,
        }
        self._state.setdefault("auditEvents", []).append(event)
        self._state["nextAuditOrdinal"] = ordinal + 1
        return event

    def _record_shared_audit(
        self,
        *,
        event_type: str,
        actor: str,
        action: str,
        resource: str,
        outcome: str,
        correlation_id: str,
        metadata: Mapping[str, Any],
    ) -> None:
        self._audit_log.record(
            AuditEvent(
                event_type=event_type,
                actor=actor,
                action=action,
                resource=resource,
                outcome=outcome,
                correlation_id=correlation_id,
                metadata=dict(metadata),
            )
        )


__all__ = [
    "GrowthService",
    "GrowthError",
    "GrowthNotFound",
    "GrowthConflict",
    "GrowthPolicyError",
    "GrowthCloseoutGateError",
    "enrich_action_with_adlift",
]
