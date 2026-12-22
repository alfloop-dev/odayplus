"""Growth workspace FastAPI sub-router.

Routes (all under /operator/growth):
  GET  /freshness          — data freshness + model version
  GET  /segments           — segment list with optional ?segment_id filter
  GET  /recommendations    — PriceOps recommendations with optional ?segment_id
  GET  /actions            — Growth Action list with optional ?segment_id / ?status
  GET  /actions/{id}       — single action detail + closeoutGate
  GET  /summary            — workspace summary counters
  POST /actions            — create draft (3 entry points, conflict gate enforced)
  POST /actions/{id}/transition   — lifecycle advance
  POST /actions/{id}/outcome      — effectiveness writeback

Auth: draft/submit/outcome writes use intervention CREATE; approval decisions
use APPROVE; lifecycle transitions use EXECUTE. Guards are passed from operator.py.
A linked AdLift report/job or native intervention additionally needs that owner's
own VIEW (and, for the intervention, its store scope); a Growth grant is neither.
Idempotency-Key is handled per-endpoint and passed to the service.
X-Correlation-Id is read from request.state.correlation_id.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from apps.api.app.routes.operator_modules.live_service import resolve_service
from modules.opsboard.application.growth import (
    GrowthCloseoutGateError,
    GrowthConflict,
    GrowthForbidden,
    GrowthNotFound,
    GrowthPolicyError,
    GrowthService,
)
from shared.governance.vocabularies import EvidenceLevel

# ---------------------------------------------------------------------------
# Request / response DTOs
# ---------------------------------------------------------------------------


class CreateActionPayload(BaseModel):
    """POST /operator/growth/actions — create draft body.

    Supports all three creation entry points:
      • from PriceOps recommendation row  (sourceRecommendationId set)
      • from recommendations entry         (sourceRecommendationId set, payload-driven)
      • direct new-action entry            (no sourceRecommendationId)
    """

    model_config = ConfigDict(extra="allow")

    name: str
    segmentId: str
    objective: str
    targetLift: float
    kind: str = "offpeak"
    observationWindowDays: int = Field(default=14, ge=1, le=365)
    observationWindow: str | None = None
    store: str = "全品牌"
    channel: str = "LINE 推播"
    budget: float = 0
    rationale: str = ""
    rollbackPlan: str = ""
    sourceRecommendationId: str | None = None
    campaignId: str | None = None
    adliftJobId: str | None = None
    interventionId: str | None = None
    adliftReportId: str | None = None
    adliftReportVersion: int | None = Field(default=None, ge=1)
    actorRoleId: str | None = None
    actorName: str | None = None

    @field_validator("name", "segmentId", "objective")
    @classmethod
    def non_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("field must not be empty")
        return v


class ConflictCheckPayload(BaseModel):
    """POST /operator/growth/conflicts/check — run the five conflict checks."""

    model_config = ConfigDict(extra="allow")

    kind: str = "offpeak"
    store: str = "全品牌"
    observationWindow: str = ""
    channel: str = "LINE 推播"
    budget: float = 0
    excludeActionId: str | None = None


class SubmitPayload(BaseModel):
    """POST /operator/growth/actions/{id}/submit — submit draft for approval."""

    actorRoleId: str | None = None
    actorName: str | None = None


class ApprovalDecisionPayload(BaseModel):
    """POST /operator/growth/approvals/{id}/decision — approve / reject."""

    decision: str
    reason: str = ""
    actorRoleId: str | None = None
    actorName: str | None = None

    @field_validator("decision")
    @classmethod
    def valid_decision(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in {"approved", "rejected"}:
            raise ValueError("decision must be 'approved' or 'rejected'")
        return v


class TransitionActionPayload(BaseModel):
    """POST /operator/growth/actions/{id}/transition — lifecycle advance."""

    targetStatus: str
    campaignId: str | None = None
    adliftJobId: str | None = None
    interventionId: str | None = None
    adliftReportId: str | None = None
    adliftReportVersion: int | None = Field(default=None, ge=1)
    actorRoleId: str | None = None
    actorName: str | None = None

    @field_validator("targetStatus")
    @classmethod
    def non_empty(cls, v: str) -> str:
        v = v.strip().upper()
        if not v:
            raise ValueError("targetStatus must not be empty")
        return v


class OutcomePayload(BaseModel):
    """POST /operator/growth/actions/{id}/outcome — effectiveness writeback."""

    outcome: str
    requiredAction: str
    observedLift: float | None = None
    evidenceLevel: EvidenceLevel | None = None
    rationale: str = ""
    actorRoleId: str | None = None
    actorName: str | None = None

    @field_validator("outcome", "requiredAction")
    @classmethod
    def non_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("field must not be empty")
        return v


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------


def create_growth_sub_router(
    service: GrowthService,
    *,
    require_view_permission_fn: Any = None,
    require_permission_fn: Any = None,
    require_approval_permission_fn: Any = None,
    require_transition_permission_fn: Any = None,
    service_resolver: Any = None,
    read_service_resolver: Any = None,
) -> APIRouter:
    """Return the Growth sub-router wired to a shared GrowthService instance."""
    router = APIRouter(prefix="/growth", tags=["operator-growth"])

    def read_service(request: Request) -> GrowthService:
        return resolve_service(request, service, read_service_resolver or service_resolver)

    def require_action_scope(request: Request, action_id: str) -> None:
        if read_service_resolver is not None:
            read_service(request).get_action(action_id)

    def verified_actor(request: Request) -> tuple[Any, str]:
        principal = getattr(request.state, "operator_principal", None)
        if principal is None or not principal.authenticated or not principal.tenant_id:
            raise HTTPException(status_code=401, detail="AUTHENTICATED_ACTOR_REQUIRED")
        role = getattr(request.state, "operator_role_id", None)
        if not role:
            raise HTTPException(status_code=401, detail="VERIFIED_ROLE_REQUIRED")
        return principal, role

    def adlift_readback_context(request: Request) -> dict[str, Any]:
        app = request.scope.get("app")
        state = getattr(app, "state", None)
        principal = getattr(request.state, "operator_principal", None)
        tenant_id = getattr(principal, "tenant_id", None) or getattr(
            getattr(principal, "scope", None), "tenant_id", None
        )
        workflow = getattr(state, "intervention_workflow", None)
        correlation_id = getattr(request.state, "correlation_id", "")
        # Decided on first use and once per request: an unlinked action asks for
        # neither owner, and a list does not repeat the same audited decision.
        granted: dict[str, bool] = {}
        readable_cases: dict[str, bool] = {}

        def may_view(resource: str) -> bool:
            if resource not in granted:
                from apps.api.oday_api.security.dependencies import build_engine, require_permission
                from shared.auth import Action

                guard = require_permission(
                    resource, Action.VIEW, engine=build_engine(audit_log=getattr(state, "audit_log", None))
                )
                try:
                    guard(request)
                    granted[resource] = True
                except HTTPException as exc:
                    if exc.status_code not in {401, 403}:
                        raise
                    granted[resource] = False
            return granted[resource]

        def may_view_case(intervention: Any) -> bool:
            if not may_view("intervention"):
                return False
            if intervention is None:
                return True
            case_id = intervention.intervention_id
            if case_id not in readable_cases:
                readable_cases[case_id] = case_in_scope(intervention)
            return readable_cases[case_id]

        def case_in_scope(intervention: Any) -> bool:
            from modules.adlift.domain.campaign import (
                CampaignForbidden,
                CampaignNotFound,
                CampaignUnavailable,
            )

            authority = getattr(workflow, "campaign_budget_authority", None)
            if authority is None:
                # Without the canonical store owner only a local run can answer.
                return not getattr(state, "require_live_data", False) and principal.scope.permits_store(
                    intervention.store_id
                )
            try:
                authority.authorize_intervention_read(
                    principal, intervention, correlation_id=correlation_id
                )
            except (CampaignForbidden, CampaignNotFound, CampaignUnavailable):
                return False
            return True

        return {
            "adlift_repository": getattr(state, "adlift_repository", None),
            "job_queue": getattr(state, "job_queue", None),
            "intervention_workflow": workflow,
            "principal": principal,
            "tenant_id": str(tenant_id) if tenant_id else None,
            "correlation_id": correlation_id,
            "authorize_adlift": lambda: may_view("adlift"),
            "authorize_intervention": may_view_case,
        }

    # Separate business permissions; a CREATE grant is not approval or execution authority.
    read_deps: list[Any] = []
    if require_view_permission_fn is not None:
        read_deps = [Depends(require_view_permission_fn)]
    write_deps: list[Any] = []
    if require_permission_fn is not None:
        write_deps = [Depends(require_permission_fn)]

    def command_authority_unconfigured() -> None:
        raise HTTPException(status_code=403, detail="GROWTH_COMMAND_AUTHORITY_UNCONFIGURED")

    approval_deps = [Depends(require_approval_permission_fn or command_authority_unconfigured)]
    transition_deps = [Depends(require_transition_permission_fn or command_authority_unconfigured)]

    # ------------------------------------------------------------------
    # Read endpoints
    # ------------------------------------------------------------------

    @router.get("/freshness", dependencies=read_deps)
    def get_freshness(request: Request) -> dict[str, Any]:
        data = read_service(request).get_freshness()
        data["correlation_id"] = request.state.correlation_id
        return data

    @router.get("/segments", dependencies=read_deps)
    def list_segments(
        request: Request,
        segment_id: str | None = Query(default=None, alias="segment_id"),
    ) -> dict[str, Any]:
        items = read_service(request).list_segments(segment_id=segment_id)
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    @router.get("/recommendations", dependencies=read_deps)
    def list_recommendations(
        request: Request,
        segment_id: str | None = Query(default=None, alias="segment_id"),
    ) -> dict[str, Any]:
        items = read_service(request).list_recommendations(segment_id=segment_id)
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    @router.get("/actions", dependencies=read_deps)
    def list_actions(
        request: Request,
        segment_id: str | None = Query(default=None, alias="segment_id"),
        action_status: str | None = Query(default=None, alias="status"),
    ) -> dict[str, Any]:
        items = read_service(request).list_actions(
            segment_id=segment_id,
            status=action_status,
            adlift_context=adlift_readback_context(request),
        )
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    @router.get("/actions/{action_id}", dependencies=read_deps)
    def get_action(action_id: str, request: Request) -> dict[str, Any]:
        try:
            data = read_service(request).get_action(
                action_id,
                adlift_context=adlift_readback_context(request),
            )
            data["correlation_id"] = request.state.correlation_id
            return data
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @router.get("/summary", dependencies=read_deps)
    def get_summary(request: Request) -> dict[str, Any]:
        summary = read_service(request).get_summary(
            adlift_context=adlift_readback_context(request),
        )
        summary["correlation_id"] = request.state.correlation_id
        return summary

    # ------------------------------------------------------------------
    # Write endpoints
    # ------------------------------------------------------------------

    @router.post("/actions", dependencies=write_deps)
    def create_action(
        body: CreateActionPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, actor_role = verified_actor(request)
            if read_service_resolver is not None and not read_service(request).list_segments(segment_id=body.segmentId):
                raise GrowthNotFound("segment unavailable")
            if read_service_resolver is not None and body.sourceRecommendationId and not any(
                row["id"] == body.sourceRecommendationId for row in read_service(request).list_recommendations()
            ):
                raise GrowthNotFound("recommendation unavailable")
            return resolve_service(request, service, service_resolver).create_action(
                name=body.name,
                segment_id=body.segmentId,
                objective=body.objective,
                target_lift=body.targetLift,
                kind=body.kind,
                observation_window_days=body.observationWindowDays,
                observation_window=body.observationWindow,
                store=body.store,
                channel=body.channel,
                budget=body.budget,
                rationale=body.rationale,
                rollback_plan=body.rollbackPlan,
                source_recommendation_id=body.sourceRecommendationId,
                campaign_id=body.campaignId,
                adlift_job_id=body.adliftJobId,
                intervention_id=body.interventionId,
                adlift_report_id=body.adliftReportId,
                adlift_report_version=body.adliftReportVersion,
                actor_role_id=actor_role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                adlift_context=adlift_readback_context(request),
            )
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GrowthForbidden as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except GrowthPolicyError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

        except GrowthConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @router.post("/actions/{action_id}/transition", dependencies=transition_deps)
    def transition_action(
        action_id: str,
        body: TransitionActionPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, actor_role = verified_actor(request)
            require_action_scope(request, action_id)
            return resolve_service(
                request, service, service_resolver
            ).transition_action(
                action_id=action_id,
                target_status=body.targetStatus,
                campaign_id=body.campaignId,
                adlift_job_id=body.adliftJobId,
                intervention_id=body.interventionId,
                adlift_report_id=body.adliftReportId,
                adlift_report_version=body.adliftReportVersion,
                actor_role_id=actor_role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                adlift_context=adlift_readback_context(request),
            )
        except GrowthForbidden as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GrowthCloseoutGateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except GrowthConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        except GrowthPolicyError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    @router.post("/actions/{action_id}/outcome", dependencies=write_deps)
    def write_outcome(
        action_id: str,
        body: OutcomePayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal = getattr(request.state, "operator_principal", None)
            if principal is None or not principal.authenticated or not principal.tenant_id:
                raise HTTPException(status_code=401, detail="AUTHENTICATED_ACTOR_REQUIRED")
            actor_role = getattr(request.state, "operator_role_id", None)
            if not actor_role:
                raise HTTPException(status_code=401, detail="VERIFIED_ROLE_REQUIRED")
            require_action_scope(request, action_id)
            return resolve_service(request, service, service_resolver).write_outcome(
                action_id=action_id,
                outcome=body.outcome,
                required_action=body.requiredAction,
                observed_lift=body.observedLift,
                evidence_level=body.evidenceLevel,
                rationale=body.rationale,
                actor_role_id=actor_role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                adlift_context=adlift_readback_context(request),
            )
        except GrowthForbidden as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GrowthCloseoutGateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except GrowthConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except GrowthPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Conflict gate + approval lifecycle (package 6 five-step builder)
    # ------------------------------------------------------------------

    @router.post("/conflicts/check", dependencies=read_deps)
    def check_conflicts(body: ConflictCheckPayload, request: Request) -> dict[str, Any]:
        result = read_service(request).check_conflicts(
            kind=body.kind,
            store=body.store,
            observation_window=body.observationWindow,
            channel=body.channel,
            budget=body.budget,
            exclude_action_id=body.excludeActionId,
        )
        result["correlation_id"] = request.state.correlation_id
        return result

    @router.post("/actions/{action_id}/submit", dependencies=write_deps)
    def submit_for_approval(
        action_id: str,
        body: SubmitPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, actor_role = verified_actor(request)
            require_action_scope(request, action_id)
            return resolve_service(
                request, service, service_resolver
            ).submit_for_approval(
                action_id=action_id,
                actor_role_id=actor_role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
            )
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GrowthPolicyError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        except GrowthConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @router.get("/approvals", dependencies=read_deps)
    def list_approvals(request: Request) -> dict[str, Any]:
        items = read_service(request).list_approvals()
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    @router.post("/approvals/{approval_id}/decision", dependencies=approval_deps)
    def decide_approval(
        approval_id: str,
        body: ApprovalDecisionPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, actor_role = verified_actor(request)
            if read_service_resolver is not None and not any(
                row["id"] == approval_id for row in read_service(request).list_approvals()
            ):
                raise GrowthNotFound("approval unavailable")
            return resolve_service(
                request, service, service_resolver
            ).resolve_approval(
                approval_id=approval_id,
                decision=body.decision,
                reason=body.reason,
                actor_role_id=actor_role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
            )
        except GrowthNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GrowthConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        except GrowthPolicyError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    @router.get("/decisions", dependencies=read_deps)
    def list_decisions(request: Request) -> dict[str, Any]:
        items = read_service(request).list_decisions()
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    return router


def _actor_name_from_role(role_id: str | None) -> str:
    return {
        "opsLead": "營運主管",
        "supportLead": "客服主管",
        "facilitiesLead": "工務主任",
        "marketingManager": "行銷經理",
        "expansionManager": "展店經理",
        "auditPm": "PM／稽核",
        "growthManager": "成長經理",
        "growthLead": "成長主管",
    }.get(role_id or "opsLead", "Operator")


__all__ = ["create_growth_sub_router"]
