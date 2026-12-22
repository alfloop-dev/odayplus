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
from collections.abc import Callable, Mapping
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


class GrowthForbidden(GrowthPolicyError):
    """The caller may not read the AdLift or intervention owner this command rests on."""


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

# Identities an action may name; everything else is resolved on readback.
_ADLIFT_LINK_FIELDS = (
    "campaignId", "adliftJobId", "interventionId", "adliftReportId", "adliftReportVersion",
)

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


def _normalize_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _extract_intervention_adlift_campaign_id(candidate: Any) -> str | None:
    """Return the bound AdLift campaign_id from an intervention only if explicitly AdLift-bound."""
    action_spec = getattr(candidate, "action_spec", None)
    if isinstance(action_spec, dict):
        budget_binding = action_spec.get("campaign_budget_binding")
        if isinstance(budget_binding, dict) and budget_binding.get("campaign_id"):
            return _normalize_optional_id(str(budget_binding["campaign_id"]))
        action_binding = action_spec.get("action_outcome_binding")
        if isinstance(action_binding, dict) and action_binding.get("source_module") == "adlift":
            ref = _normalize_optional_id(str(action_binding.get("action_ref") or ""))
            if ref:
                return ref
    outcome = getattr(candidate, "outcome", None)
    if outcome is not None and getattr(outcome, "source_module", None) == "adlift":
        ref = _normalize_optional_id(getattr(outcome, "action_ref", None))
        if ref:
            return ref
    effect = getattr(candidate, "effect", None)
    if effect is not None and getattr(effect, "source_module", None) == "adlift":
        ref = _normalize_optional_id(getattr(effect, "action_ref", None))
        if ref:
            return ref
    return None


def _is_adlift_intervention(candidate: Any) -> bool:
    kind = getattr(candidate, "kind", None)
    kind_val = getattr(kind, "value", kind)
    if kind_val == "AD_CAMPAIGN":
        return True
    action_spec = getattr(candidate, "action_spec", None)
    if isinstance(action_spec, dict):
        action_binding = action_spec.get("action_outcome_binding")
        if isinstance(action_binding, dict) and action_binding.get("source_module") == "adlift":
            return True
    outcome = getattr(candidate, "outcome", None)
    if outcome is not None and getattr(outcome, "source_module", None) == "adlift":
        return True
    effect = getattr(candidate, "effect", None)
    if effect is not None and getattr(effect, "source_module", None) == "adlift":
        return True
    return False


def _reverse_lookup_linked_intervention(
    action_id: str | None,
    *,
    intervention_workflow: Any | None,
    effective_tenant: str | None,
) -> Any | None:
    """Only reverse-resolve when a single same-tenant AD_CAMPAIGN case explicitly names this action."""
    if not action_id or intervention_workflow is None:
        return None
    repo = getattr(intervention_workflow, "repository", None)
    list_all = getattr(repo, "list_all", None)
    if not callable(list_all):
        return None
    resolver = getattr(intervention_workflow, "_resolve_case_tenant_for_readback", None)
    matches = []
    try:
        candidates = list_all()
    except Exception:
        return None
    for candidate in candidates:
        if not _is_adlift_intervention(candidate):
            continue
        action_spec = getattr(candidate, "action_spec", None)
        explicit_action = action_spec.get("growth_action_id") if isinstance(action_spec, dict) else None
        trigger_ref = getattr(candidate, "trigger_ref", None)
        if explicit_action != action_id and trigger_ref != action_id:
            continue
        if effective_tenant is not None and callable(resolver):
            if resolver(candidate) != effective_tenant:
                continue
        matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def _read_job_receipt(
    job_id: str,
    *,
    job_queue: Any,
    tenant: str | None,
    authority: Any | None,
    principal: Any | None,
    correlation_id: str,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Return (receipt, job status, refusal reason) under the AdLift job owner's own checks."""
    from shared.auth import Action as AuthAction
    from shared.infrastructure.persistence.job_receipts import (
        JobReceiptIncompleteError,
        TenantScopedJobReceiptStore,
    )

    store = TenantScopedJobReceiptStore(queue=job_queue, service="adlift.incrementality")
    try:
        receipt = store.get(tenant or "__local__", job_id)
    except JobReceiptIncompleteError:
        return None, "incomplete", "job_not_found"
    if receipt is None:
        return None, None, "job_not_found"
    if "_canonical_adlift_bound_job" in receipt:
        try:
            if authority is None or principal is None:
                return None, None, "job_scope_denied"
            authority.authorize_bound_job(
                principal, receipt, action=AuthAction.VIEW, correlation_id=correlation_id
            )
        except Exception:
            return None, None, "job_scope_denied"
    return receipt, str(receipt.get("status") or "succeeded"), None


def _receipt_campaign_report(
    receipt: Mapping[str, Any], campaign_id: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the receipt's one report for this campaign, or why there is none."""
    raw = receipt.get("reports")
    if not isinstance(raw, list):
        return None, "job_campaign_mismatch"
    if campaign_id:
        report = next(
            (r for r in raw if isinstance(r, dict) and r.get("campaign_id") == campaign_id), None
        )
        return report, None if report is not None else "job_campaign_mismatch"
    if len(raw) == 1 and isinstance(raw[0], dict) and _normalize_optional_id(raw[0].get("campaign_id")):
        return raw[0], None
    return None, "job_campaign_ambiguous"


def _binding_result(**fields: Any) -> dict[str, Any]:
    """The one shape every resolver branch returns, so no caller meets a missing key."""
    return {
        "linked": False,
        "has_mismatch": False,
        "mismatch_reasons": [],
        "access_denied": [],
        "campaign_id": None,
        "job_id": None,
        "requested_job_id": None,
        "job_status": None,
        "receipt": None,
        "intervention": None,
        "intervention_id": None,
        "cases": [],
        "report_dict": None,
        "report_stage": None,
        "readiness_report_id": None,
        **fields,
    }


def _adlift_observed_lift(report: Mapping[str, Any]) -> float | None:
    """Percent lift the saved report shows: its increment over its own counterfactual.

    Both numbers describe the report's estimated cohort, so the verdict, the
    displayed lift and the evidence rung all come from the same record.
    """
    incremental = report.get("incremental_revenue")
    surface = report.get("surface_revenue")
    if not isinstance(incremental, (int, float)) or not isinstance(surface, (int, float)):
        return None
    baseline = surface - incremental
    if baseline <= 0:
        return None
    return round(incremental / baseline * 100, 2)


def _resolve_and_verify_adlift_binding(
    action: Mapping[str, Any],
    *,
    adlift_repository: Any | None = None,
    job_queue: Any | None = None,
    intervention_workflow: Any | None = None,
    principal: Any | None = None,
    tenant_id: str | None = None,
    correlation_id: str = "",
    authorize_adlift: Callable[[], bool] | None = None,
    authorize_intervention: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """Single source of truth for verifying and resolving action/campaign/job/report/intervention bindings.

    Growth holds no report or case of its own, so each owner's VIEW applies
    before anything of that owner is read. A missing authorizer is a refusal.
    """
    action_id = _normalize_optional_id(action.get("id"))
    campaign_id = _normalize_optional_id(action.get("campaignId"))
    requested_job_id = _normalize_optional_id(action.get("adliftJobId"))
    stored_intervention_id = intervention_id = _normalize_optional_id(action.get("interventionId"))
    pinned = (
        _normalize_optional_id(action.get("adliftReportId")),
        _normalize_optional_int(action.get("adliftReportVersion")),
    )

    effective_tenant = (
        tenant_id
        or getattr(getattr(principal, "scope", None), "tenant_id", None)
        or getattr(principal, "tenant_id", None)
    )

    if not (campaign_id or requested_job_id or intervention_id or pinned[0]):
        reverse_case = _reverse_lookup_linked_intervention(
            action_id,
            intervention_workflow=intervention_workflow,
            effective_tenant=effective_tenant,
        )
        if reverse_case is None:
            if pinned[1] is None:
                return _binding_result()
            # A version of no report names nothing to verify it against.
            return _binding_result(linked=True, has_mismatch=True,
                                   mismatch_reasons=["report_identity_required"])
        intervention_id = reverse_case.intervention_id

    mismatch_reasons: list[str] = []
    access_denied: list[str] = []

    def _add_mismatch(reason: str) -> None:
        if reason not in mismatch_reasons:
            mismatch_reasons.append(reason)

    def _case_readable(candidate: Any | None) -> bool:
        if authorize_intervention is not None and authorize_intervention(candidate):
            return True
        if "intervention_view_denied" not in access_denied:
            access_denied.append("intervention_view_denied")
        return False

    intervention = None
    if intervention_id and intervention_workflow is None:
        # An identity nobody can check is refused, not skipped.
        _add_mismatch("intervention_unverifiable")
    elif intervention_id:
        candidate = intervention_workflow.get(intervention_id)
        resolver = getattr(intervention_workflow, "_resolve_case_tenant_for_readback", None)
        case_tenant = resolver(candidate) if candidate is not None and callable(resolver) else None
        if candidate is not None and effective_tenant is not None and case_tenant != effective_tenant:
            _add_mismatch("intervention_tenant_mismatch")
        elif not _case_readable(candidate):
            intervention_id = stored_intervention_id
        elif candidate is None:
            _add_mismatch("intervention_not_found")
        else:
            candidate_campaign_id = (
                _extract_intervention_adlift_campaign_id(candidate)
                if _is_adlift_intervention(candidate)
                else None
            )
            action_spec = getattr(candidate, "action_spec", None)
            bound_growth_action_id = (
                _normalize_optional_id(action_spec.get("growth_action_id"))
                if isinstance(action_spec, dict)
                else None
            )
            if candidate_campaign_id is None:
                _add_mismatch("intervention_campaign_unbound")
            elif campaign_id and candidate_campaign_id != campaign_id:
                _add_mismatch("intervention_campaign_mismatch")
            elif bound_growth_action_id and action_id and bound_growth_action_id != action_id:
                _add_mismatch("intervention_action_mismatch")
            else:
                intervention = candidate
                campaign_id = candidate_campaign_id

    adlift_readable = authorize_adlift is not None and authorize_adlift()
    if not adlift_readable:
        access_denied.append("adlift_view_denied")

    authority = getattr(intervention_workflow, "campaign_budget_authority", None)
    job_id = requested_job_id
    job_status: str | None = None
    receipt: dict[str, Any] | None = None
    receipt_report: dict[str, Any] | None = None
    if adlift_readable and requested_job_id and not mismatch_reasons:
        if job_queue is None:
            _add_mismatch("job_unverifiable")
        else:
            receipt, job_status, refusal = _read_job_receipt(
                requested_job_id,
                job_queue=job_queue,
                tenant=effective_tenant,
                authority=authority,
                principal=principal,
                correlation_id=correlation_id,
            )
            if receipt is not None:
                receipt_report, refusal = _receipt_campaign_report(receipt, campaign_id)
            if refusal is not None:
                receipt = None
                _add_mismatch(refusal)
            else:
                campaign_id = campaign_id or _normalize_optional_id(receipt_report["campaign_id"])

    # The campaign authority names the current report. While its native round has
    # no outcome that report is approval evidence; the round's one outcome then
    # replaces it for the same action, so neither may be frozen into a draft.
    canonical: dict[str, Any] | None = None
    formal: dict[str, Any] | None = None
    readiness_id: str | None = None
    round_case_ids: list[str] = []
    if (
        adlift_readable
        and not mismatch_reasons
        and authority is not None
        and principal is not None
        and campaign_id
    ):
        try:
            report_obj = authority.current_reports(
                principal, correlation_id=correlation_id, campaign_id=campaign_id
            )
            if report_obj is not None:
                canonical = report_obj.to_dict()
                readiness, native = authority.round_readback(
                    principal.scope.tenant_id, campaign_id
                )
                readiness_id = readiness.report_id
                if native is not None:
                    round_case_ids = [case_id for _store_id, case_id in native.cases]
                    formal = native.outcome
        except Exception:
            canonical = None
            _add_mismatch("report_unverifiable")
        if canonical is not None and intervention is not None:
            bound = isinstance(intervention.action_spec.get("campaign_budget_binding"), dict)
            if (bound or round_case_ids) and intervention.intervention_id not in round_case_ids:
                _add_mismatch("intervention_round_superseded")
        if formal is not None:
            selected = formal["selection"]
            pre_execution = {readiness_id}
            if requested_job_id == formal["job_id"]:
                pass
            elif requested_job_id is None or any(
                item.get("campaign_id") == campaign_id
                and item.get("configuration_revision") == selected["configuration_revision"]
                for item in (receipt or {}).get("_canonical_adlift_bound_job", {}).get("selections", ())
            ):
                # A round binds one outcome: its other bound jobs ran before execution.
                if receipt_report is not None:
                    pre_execution.add(receipt_report["report_id"])
                job_id, job_status, receipt, receipt_report = formal["job_id"], "succeeded", None, None
            if pinned[0] in pre_execution:
                pinned = (None, None)

    # Cross-check pinned report identity/version across action, job receipt, and intervention.
    identities: list[tuple[str | None, int | None, str]] = [(*pinned, "report_version_mismatch")]
    if receipt_report is not None:
        identities.append((
            _normalize_optional_id(receipt_report.get("report_id")),
            _normalize_optional_int(receipt_report.get("report_version")),
            "report_version_mismatch",
        ))
    if intervention is not None and adlift_readable:
        for record in (getattr(intervention, "outcome", None), getattr(intervention, "effect", None)):
            identities.append((
                _normalize_optional_id(getattr(record, "report_id", None)),
                _normalize_optional_int(getattr(record, "report_version", None)),
                "intervention_report_version_mismatch",
            ))
    expected_id: str | None = None
    expected_version: int | None = None
    for r_id, r_version, reason in identities:
        expected_id = expected_id if expected_id is not None else r_id
        expected_version = expected_version if expected_version is not None else r_version
        if r_id not in (None, expected_id) or r_version not in (None, expected_version):
            _add_mismatch(reason)

    def _is_expected(report_id: Any, report_version: Any) -> bool:
        return expected_id in (None, report_id) and expected_version in (None, report_version)

    report_dict: dict[str, Any] | None = None
    if adlift_readable and campaign_id and not mismatch_reasons:
        expects = expected_id is not None or expected_version is not None
        history = (
            adlift_repository.history(campaign_id)
            if adlift_repository is not None and (authority is None or receipt_report is not None)
            else ()
        )
        if canonical is not None and _is_expected(canonical["report_id"], canonical["report_version"]):
            report_dict = canonical
        elif expects or authority is not None:
            exact = next(
                (item for item in history if expects and _is_expected(item.report_id, item.report_version)),
                None,
            )
            if exact is not None:
                report_dict = exact.to_dict()
            elif canonical is not None or pinned != (None, None):
                _add_mismatch("report_version_mismatch")
            else:
                report_dict = receipt_report
        elif adlift_repository is not None:
            latest = adlift_repository.latest_for_campaign(campaign_id)
            report_dict = latest.to_dict() if latest is not None else None

    report_stage: str | None = None
    if canonical is not None and report_dict is not None:
        report_stage = (
            "OUTCOME"
            if formal is not None and report_dict["report_id"] == formal["selection"]["report_id"]
            else "READINESS"
        )

    # Maturity is a fact about every case of the round, not only the linked one.
    cases: list[Any] = []
    if not mismatch_reasons:
        for case_id in dict.fromkeys((*([intervention.intervention_id] if intervention else ()), *round_case_ids)):
            candidate = intervention if intervention and case_id == intervention.intervention_id else (
                intervention_workflow.get(case_id)
            )
            if not _case_readable(candidate):
                continue
            if candidate is None:
                _add_mismatch("intervention_not_found")
                continue
            cases.append(candidate)
        if intervention is None and len(round_case_ids) == 1 and cases:
            intervention = cases[0]

    has_mismatch = bool(mismatch_reasons)
    return _binding_result(
        linked=True,
        has_mismatch=has_mismatch,
        mismatch_reasons=mismatch_reasons,
        access_denied=access_denied,
        campaign_id=campaign_id,
        job_id=job_id,
        requested_job_id=requested_job_id,
        job_status=None if has_mismatch else job_status,
        receipt=None if has_mismatch else receipt,
        intervention=None if has_mismatch else intervention,
        intervention_id=(
            intervention.intervention_id if intervention is not None and not has_mismatch else intervention_id
        ),
        cases=[] if has_mismatch else cases,
        report_dict=None if has_mismatch else report_dict,
        report_stage=None if has_mismatch else report_stage,
        readiness_report_id=None if has_mismatch else readiness_id,
    )


def _verified_adlift_link(requested: Mapping[str, Any], **owners: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify a link a command supplies; return the fields to store and the resolution.

    Only what the caller named is stored, plus the campaign it proves. The job
    or report the campaign currently resolves to stays a readback: storing it
    would pin a draft to its pre-execution analysis.
    """
    resolved = _resolve_and_verify_adlift_binding(requested, **owners)
    named = {
        "adlift_view_denied": ("campaignId", "adliftJobId", "adliftReportId", "adliftReportVersion"),
        "intervention_view_denied": ("interventionId",),
    }
    for reason in resolved["access_denied"]:
        if any(requested.get(field) is not None for field in named[reason]):
            raise GrowthForbidden(f"ADLIFT_LINK_READ_DENIED: {reason}")
    if resolved["has_mismatch"]:
        raise GrowthConflict(f"ADLIFT_LINK_MISMATCH: {','.join(resolved['mismatch_reasons'])}")
    link = {field: requested.get(field) for field in _ADLIFT_LINK_FIELDS}
    link["campaignId"] = resolved["campaign_id"]
    return link, resolved


def _native_maturity(cases: list[Any]) -> dict[str, Any]:
    """Maturity and qualification over every native case a result rests on."""
    now = datetime.now(UTC)
    states: list[bool | None] = [
        bool(case.effect.observation_mature)
        if case.effect is not None
        else bool(case.observation_window.is_mature(now=now))
        if case.observation_window is not None
        else None
        for case in cases
    ]
    mature = None if None in states else all(states)
    evaluated = all(case.effect is not None for case in cases)
    reasons = [
        reason
        for case in cases
        if case.effect is not None
        for reason in case.effect.disqualification_reasons
    ]
    if mature and not evaluated:
        # Elapsed time alone qualifies nothing; the sweep still has to judge it.
        reasons.append("outcome_not_evaluated")
    return {
        "mature": mature,
        "qualified": (
            all(case.effect.outcome_qualified for case in cases)
            if evaluated
            else False
            if mature
            else None
        ),
        "reasons": list(dict.fromkeys(reasons)),
    }


def enrich_action_with_adlift(action: dict[str, Any], **owners: Any) -> dict[str, Any]:
    """Attach persisted AdLift report/job and maturity readback to a linked action.

    Read-only composition over existing canonical owners; never creates a second
    report store, never fabricates demo metrics, and refuses cross-tenant or
    mismatched campaign/job/report/intervention bindings. ``owners`` are those of
    :func:`_resolve_and_verify_adlift_binding`.
    """
    resolved = _resolve_and_verify_adlift_binding(action, **owners)
    if not resolved["linked"]:
        return action

    has_mismatch = resolved["has_mismatch"]
    mismatch_reasons = resolved["mismatch_reasons"]
    access_denied = resolved["access_denied"]
    adlift_readable = "adlift_view_denied" not in access_denied
    campaign_id = resolved["campaign_id"]
    job_id = resolved["job_id"]
    receipt = resolved["receipt"]
    intervention = resolved["intervention"]
    cases = resolved["cases"]
    report_dict = resolved["report_dict"]
    report_stage = resolved["report_stage"]

    observation_mature: bool | None = None
    outcome_qualified: bool | None = None
    disqualification_reasons: list[str] = []
    if has_mismatch:
        outcome_qualified = False
        disqualification_reasons = list(mismatch_reasons)
    elif "intervention_view_denied" in access_denied:
        outcome_qualified = False
    elif cases:
        native = _native_maturity(cases)
        observation_mature = native["mature"]
        outcome_qualified = native["qualified"]
        disqualification_reasons = native["reasons"]
    else:
        observation_mature = {"MATURE": True, "OBSERVING": False}.get(_observation_window(action)["status"])
    if not has_mismatch and access_denied:
        disqualification_reasons = [*disqualification_reasons, *access_denied]
    effect = intervention.effect if intervention is not None else None

    adlift_payload: dict[str, Any] = {
        "status": "AVAILABLE" if (not has_mismatch and (report_dict is not None or receipt is not None)) else "UNAVAILABLE",
        "campaignId": campaign_id,
        "jobId": resolved["requested_job_id"] if has_mismatch else job_id,
        "jobStatus": resolved["job_status"],
        "reportId": report_dict.get("report_id") if report_dict else None,
        "reportVersion": report_dict.get("report_version") if report_dict else None,
        "reportStage": report_stage,
        "readinessReportId": resolved["readiness_report_id"],
        "interventionId": resolved["intervention_id"],
        "interventionIds": [case.intervention_id for case in cases],
        "interventionStatus": intervention.status.value if intervention is not None else None,
        "reportEndpoint": (
            f"/api/v1/adlift/reports/{campaign_id}"
            if campaign_id and adlift_readable and not has_mismatch
            else None
        ),
        "jobEndpoint": (
            f"/api/v1/adlift/incrementality-jobs/{job_id}"
            if job_id and adlift_readable and not has_mismatch
            else None
        ),
        "dataSource": "SIMULATED",
        "banditEnabled": False,
        "maturityStatus": (
            "MATURE" if observation_mature else "UNAVAILABLE" if observation_mature is None else "IMMATURE"
        ),
        "observationMature": observation_mature,
        "outcomeQualified": outcome_qualified,
        "disqualificationReasons": disqualification_reasons,
        "mismatchReasons": mismatch_reasons,
        "accessDeniedReasons": access_denied,
        "auditEventId": (effect.audit_event_id or None) if effect is not None else None,
        "causalClaimAllowed": False,
        "observedLift": None,
    }
    if report_dict is not None:
        control_ids = list(report_dict.get("control_store_ids") or ())
        # A report or receipt saved before matching diagnostics existed never
        # recorded control eligibility: its count and coverage stay unknown.
        eff_controls = report_dict.get("effective_control_count")
        uncertainty = list(report_dict.get("uncertainty_reasons") or ())
        if report_dict.get("matching_mode") is None:
            uncertainty = list(dict.fromkeys((*uncertainty, "matching_diagnostics_unavailable")))
        placebo = report_dict.get("placebo_test")
        adlift_payload.update(
            {
                "measurementMethod": report_dict.get("measurement_method"),
                "matchingMode": report_dict.get("matching_mode"),
                "treatmentStoreIds": list(report_dict.get("treatment_store_ids") or ()),
                "controlStoreIds": control_ids,
                "effectiveControlCount": eff_controls,
                "preTrendStatus": report_dict.get("pre_trend_status"),
                "placeboStatus": placebo.get("status") if isinstance(placebo, dict) else None,
                "incrementalRevenue": report_dict.get("incremental_revenue"),
                "incrementalGrossMargin": report_dict.get("incremental_gross_margin"),
                "surfaceRevenue": report_dict.get("surface_revenue"),
                "iromi": report_dict.get("iromi"),
                "observedLift": _adlift_observed_lift(report_dict),
                "estimationScope": report_dict.get("estimation_scope"),
                "evidenceLevel": report_dict.get("evidence_level"),
                "evidenceAssessable": report_dict.get("evidence_assessable"),
                "causalClaimAllowed": (
                    report_dict.get("causal_claim_allowed") is True
                    and not uncertainty
                    and not access_denied
                    and report_stage != "READINESS"
                ),
                "recommendation": report_dict.get("recommendation"),
                "uncertaintyReasons": uncertainty,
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


def _as_judged(action: dict[str, Any]) -> dict[str, Any]:
    """The action as its verdict would find it.

    Judging a matured OBSERVING action is what makes it outcome-ready (see
    ``GrowthService.write_outcome``), so the gate offered for that judgement
    reads it at that stage. Elapsed time alone still changes no status.
    """
    if action.get("status") == "OBSERVING" and _observation_window(action)["status"] == "MATURE":
        return {**action, "status": "OUTCOME_READY"}
    return action


def _closeout_gate(action: dict[str, Any]) -> dict[str, Any]:
    adlift = action.get("adlift")
    if isinstance(adlift, dict):
        if adlift.get("mismatchReasons"):
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "AdLift 綁定識別或版本不一致，已拒絕宣稱有效或結案。",
            }
        if adlift.get("accessDeniedReasons"):
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "目前帳號沒有所連結 AdLift 報表或介入案件的讀取權限，無法判定成效或結案。",
            }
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
        if adlift.get("reportStage") == "READINESS":
            return {
                "outcome": "PENDING",
                "canClose": False,
                "requiredAction": "CONTINUE_OBSERVATION",
                "reason": "目前僅有執行前的就緒報表，尚未取得執行後的正式結果，不可判定成效或結案。",
            }
        if adlift.get("effectiveControlCount") == 0:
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
        if adlift.get("causalClaimAllowed") is not True or adlift.get("outcomeQualified") is False:
            return {
                "outcome": "INCONCLUSIVE",
                "canClose": False,
                "requiredAction": "STRENGTHEN_EVIDENCE",
                "reason": "因果可信度或結果資格不足（未達 L3 或有混雜事件），不可直接結案。",
            }
    status = action.get("status", "DRAFT")
    if _observation_window(action)["status"] != "MATURE":
        status = "OBSERVING"
    # A linked action is judged on its saved AdLift report, never on numbers
    # stored or supplied beside it.
    basis = adlift if isinstance(adlift, dict) else action
    outcome = _judge_effectiveness(
        status=status,
        observed_lift=basis.get("observedLift"),
        target_lift=float(action.get("targetLift") or 0),
        evidence_level=basis.get("evidenceLevel"),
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

    def _adlift_owners(
        self,
        adlift_context: Mapping[str, Any] | None,
        *,
        tenant_id: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """The existing owners and the caller's read authority over them."""
        ctx = adlift_context or {}
        return {
            "adlift_repository": ctx.get("adlift_repository") or self._adlift_repository,
            "job_queue": ctx.get("job_queue") or self._adlift_job_queue,
            "intervention_workflow": ctx.get("intervention_workflow") or self._intervention_workflow,
            "principal": ctx.get("principal"),
            "tenant_id": ctx.get("tenant_id") or tenant_id or self._tenant_id,
            "correlation_id": str(ctx.get("correlation_id") or correlation_id),
            "authorize_adlift": ctx.get("authorize_adlift"),
            "authorize_intervention": ctx.get("authorize_intervention"),
        }

    def _enrich_action(
        self,
        action: dict[str, Any],
        adlift_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        enrich_action_with_adlift(action, **self._adlift_owners(adlift_context))
        action["observation"] = _observation_window(action)
        action["closeoutGate"] = _closeout_gate(_as_judged(action))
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

    def get_summary(self, *, adlift_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if self._require_canonical:
            self._refresh_canonical()
        actions = self._state["actions"]
        segments = self._state["segments"]
        enriched_actions = [self._enrich_action(_clone(a), adlift_context) for a in actions]
        active_count = sum(1 for a in enriched_actions if a.get("status") in _ACTIVE_STATUSES)
        effective_count = sum(1 for a in enriched_actions if _closeout_gate(a)["outcome"] == "EFFECTIVE")
        blocked_closeout_count = sum(
            1
            for a in enriched_actions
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
        adlift_report_id: str | None = None,
        adlift_report_version: int | None = None,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
        adlift_context: Mapping[str, Any] | None = None,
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
        norm_report_id = _normalize_optional_id(adlift_report_id)
        norm_report_version = _normalize_optional_int(adlift_report_version)
        replay_payload: dict[str, Any] = {
            "name": name, "segmentId": segment_id, "objective": objective,
            "targetLift": target_lift, "kind": draft_kind,
            "observationWindowDays": observation_window_days,
            "observationWindow": observation_window, "store": store, "channel": channel,
            "budget": budget, "rationale": rationale, "rollbackPlan": rollback_plan,
            "sourceRecommendationId": source_recommendation_id,
        }
        if (
            norm_campaign_id is not None
            or norm_adlift_job_id is not None
            or norm_intervention_id is not None
            or norm_report_id is not None
            or norm_report_version is not None
        ):
            replay_payload["campaignId"] = norm_campaign_id
            replay_payload["adliftJobId"] = norm_adlift_job_id
            replay_payload["interventionId"] = norm_intervention_id
            if norm_report_id is not None or norm_report_version is not None:
                replay_payload["adliftReportId"] = norm_report_id
                replay_payload["adliftReportVersion"] = norm_report_version
        replay_key, request_sha, cached = self._command_replay(
            operation="create_action", actor_name=actor_name, actor_role_id=actor_role_id,
            tenant_id=tenant_id, idempotency_key=idempotency_key,
            payload=replay_payload,
        )
        if cached is not None:
            self._find_action(cached["id"])
            return cached

        link: dict[str, Any] = {
            "campaignId": norm_campaign_id,
            "adliftJobId": norm_adlift_job_id,
            "interventionId": norm_intervention_id,
            "adliftReportId": norm_report_id,
            "adliftReportVersion": norm_report_version,
        }
        linked_report: dict[str, Any] = {}
        if any(value is not None for value in link.values()):
            link, resolved = _verified_adlift_link(
                link, **self._adlift_owners(adlift_context, tenant_id=tenant_id, correlation_id=correlation_id)
            )
            linked_report = resolved["report_dict"] or {}

        action_id = _new_action_id()
        now = _now_iso()
        new_action: dict[str, Any] = {
            "id": action_id,
            "name": name,
            "kind": draft_kind,
            "segmentId": segment_id,
            "sourceRecommendationId": source_recommendation_id,
            **link,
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
                **link,
                "observedAdliftReportId": linked_report.get("report_id"),
                "observedAdliftReportVersion": linked_report.get("report_version"),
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
            **link,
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
        campaign_id: str | None = None,
        adlift_job_id: str | None = None,
        intervention_id: str | None = None,
        adlift_report_id: str | None = None,
        adlift_report_version: int | None = None,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
        adlift_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Advance a Growth Action through its lifecycle."""
        action = self._find_action(action_id)
        norm_campaign_id = _normalize_optional_id(campaign_id)
        norm_adlift_job_id = _normalize_optional_id(adlift_job_id)
        norm_intervention_id = _normalize_optional_id(intervention_id)
        norm_report_id = _normalize_optional_id(adlift_report_id)
        norm_report_version = _normalize_optional_int(adlift_report_version)
        link_supplied = any(
            value is not None
            for value in (
                norm_campaign_id,
                norm_adlift_job_id,
                norm_intervention_id,
                norm_report_id,
                norm_report_version,
            )
        )
        replay_payload: dict[str, Any] = {"actionId": action_id, "targetStatus": target_status}
        if link_supplied:
            replay_payload.update(
                {
                    "campaignId": norm_campaign_id,
                    "adliftJobId": norm_adlift_job_id,
                    "interventionId": norm_intervention_id,
                    "adliftReportId": norm_report_id,
                    "adliftReportVersion": norm_report_version,
                }
            )
        replay_key, request_sha, cached = self._command_replay(
            operation="transition_action", payload=replay_payload,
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
        if link_supplied:
            for field_name, incoming_val in (
                ("campaignId", norm_campaign_id),
                ("adliftJobId", norm_adlift_job_id),
                ("interventionId", norm_intervention_id),
                ("adliftReportId", norm_report_id),
                ("adliftReportVersion", norm_report_version),
            ):
                existing_val = action.get(field_name)
                if incoming_val is not None and existing_val is not None and incoming_val != existing_val:
                    raise GrowthConflict(f"ADLIFT_BINDING_IMMUTABLE: {field_name}")
            link, _resolved = _verified_adlift_link(
                {
                    "id": action_id,
                    "campaignId": norm_campaign_id or action.get("campaignId"),
                    "adliftJobId": norm_adlift_job_id or action.get("adliftJobId"),
                    "interventionId": norm_intervention_id or action.get("interventionId"),
                    "adliftReportId": norm_report_id or action.get("adliftReportId"),
                    "adliftReportVersion": norm_report_version or action.get("adliftReportVersion"),
                },
                **self._adlift_owners(adlift_context, tenant_id=tenant_id, correlation_id=correlation_id),
            )
        if target_status == "CLOSED":
            gate = _closeout_gate(self._enrich_action(_clone(action), adlift_context))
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
        if link_supplied:
            action.update(link)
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

        This endpoint accepts OUTCOME_READY actions, and OBSERVING ones whose
        server-recorded window has matured (they move to OUTCOME_READY here).
        If outcome==EFFECTIVE and required_action==CLOSE, the action moves to
        CLOSED — but only when the derived gate also confirms canClose=True.

        An AdLift-linked action is judged on its saved report: the lift and rung
        come from that record, and a caller value that differs is refused.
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
        if action["status"] not in {*_OUTCOME_STAGES, "OBSERVING"}:
            raise GrowthConflict(
                f"outcome writeback is only valid for matured OBSERVING, OUTCOME_READY or CLOSED "
                f"actions; current status: {action['status']}"
            )

        if _observation_window(action)["status"] != "MATURE":
            raise GrowthConflict("OBSERVATION_WINDOW_NOT_MATURE")

        # The write boundary for this action's evidence claim. An unrecognised
        # rung is refused here rather than stored, and omitting the field leaves
        # the existing claim alone instead of overwriting it with a default.
        rated_evidence_level = coerce_evidence_level(evidence_level, field="evidenceLevel")
        decision_provenance = self._decision_source_provenance(action)

        enriched_candidate = self._enrich_action(_clone(action), adlift_context)
        adlift_info = enriched_candidate.get("adlift")
        if isinstance(adlift_info, dict) and adlift_info["accessDeniedReasons"]:
            # A verdict nobody was allowed to read the evidence for is not one.
            raise GrowthForbidden(
                f"ADLIFT_OUTCOME_READ_DENIED: {','.join(adlift_info['accessDeniedReasons'])}"
            )

        if isinstance(adlift_info, dict):
            # The saved report is the only basis. A caller may restate its
            # numbers, never replace them; no report means no numbers at all.
            available = adlift_info.get("status") == "AVAILABLE"
            effective_lift = adlift_info.get("observedLift") if available else None
            effective_evidence_level = (
                coerce_evidence_level(adlift_info.get("evidenceLevel"), field="adlift.evidenceLevel")
                if available
                else None
            )
            if observed_lift is not None and (
                effective_lift is None or abs(float(observed_lift) - effective_lift) > 0.005
            ):
                raise GrowthConflict("ADLIFT_OUTCOME_CONTRADICTS_REPORT: observedLift")
            if rated_evidence_level is not None and rated_evidence_level != effective_evidence_level:
                raise GrowthConflict("ADLIFT_OUTCOME_CONTRADICTS_REPORT: evidenceLevel")
        else:
            effective_lift = observed_lift
            effective_evidence_level = rated_evidence_level
            if observed_lift is not None:
                enriched_candidate["observedLift"] = observed_lift
            if rated_evidence_level is not None:
                enriched_candidate["evidenceLevel"] = rated_evidence_level.value

        derived = _closeout_gate(_as_judged(enriched_candidate))
        effective_outcome = (
            derived["outcome"]
            if outcome == "EFFECTIVE" and derived["outcome"] != "EFFECTIVE"
            else outcome
        )

        if action["status"] == "OBSERVING":
            # Matured (checked above): judging it is what makes it outcome-ready.
            action["status"] = "OUTCOME_READY"
            self._append_audit_event(
                action="growth.action.outcome_ready",
                actor_role_id=actor_role_id,
                actor_name=actor_name,
                category="workflow",
                message=f"Growth Action {action_id} transitioned OBSERVING → OUTCOME_READY on its matured window.",
                metadata={"actionId": action_id, "previousStatus": "OBSERVING", "status": "OUTCOME_READY",
                          "idempotencyKey": idempotency_key},
            )
            self._record_shared_audit(
                event_type="operator.growth.action.transition",
                actor=actor_name,
                action="transition_action",
                resource=f"operator/growth/actions/{action_id}",
                outcome="accepted",
                correlation_id=correlation_id,
                metadata={"actionId": action_id, "previousStatus": "OBSERVING", "status": "OUTCOME_READY",
                          "trigger": "outcome_on_matured_window"},
            )
        if isinstance(adlift_info, dict):
            action["observedLift"] = effective_lift
            action["evidenceLevel"] = (
                effective_evidence_level.value if effective_evidence_level is not None else None
            )
        else:
            if observed_lift is not None:
                action["observedLift"] = observed_lift
            if effective_evidence_level is not None:
                action["evidenceLevel"] = effective_evidence_level.value
        if rationale:
            action["rationale"] = rationale
        action["growthOutcome"] = effective_outcome

        if effective_outcome == "EFFECTIVE" and required_action == "CLOSE" and derived["canClose"]:
            action["status"] = "CLOSED"
            if isinstance(adlift_info, dict):
                # A later analysis must not change what this verdict rests on.
                action["adliftJobId"] = adlift_info["jobId"]
                action["adliftReportId"] = adlift_info["reportId"]
                action["adliftReportVersion"] = adlift_info["reportVersion"]
        elif effective_outcome == "INEFFECTIVE":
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
        }.get(effective_outcome, effective_outcome)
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

        audit_metadata: dict[str, Any] = {
            "actionId": action_id,
            "outcome": effective_outcome,
            "requiredAction": required_action,
            "observedLift": effective_lift,
            "evidenceLevel": (
                effective_evidence_level.value if effective_evidence_level is not None else None
            ),
            "newStatus": action["status"],
            "idempotencyKey": idempotency_key,
        }
        if effective_outcome != outcome:
            audit_metadata["requestedOutcome"] = outcome
        if isinstance(adlift_info, dict):
            audit_metadata["adliftJobId"] = adlift_info["jobId"]
            audit_metadata["adliftReportId"] = adlift_info["reportId"]
            audit_metadata["adliftReportVersion"] = adlift_info["reportVersion"]
        audit = self._append_audit_event(
            action="growth.action.outcome",
            actor_role_id=actor_role_id,
            actor_name=actor_name,
            category="workflow",
            message=f"Growth Action {action_id} outcome recorded: {effective_outcome}.",
            metadata=audit_metadata,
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
            "growth_outcome": effective_outcome,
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
    "GrowthForbidden",
    "enrich_action_with_adlift",
]
