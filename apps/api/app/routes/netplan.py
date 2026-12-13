from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from apps.api.oday_api.runtime_mode import live_data_required
from models.shared_ml import (
    ProductionExecutionConfigurationError,
    production_execution_required,
)
from shared.audit import AuditEvent, InMemoryAuditLog
from shared.infrastructure.persistence.feature_flags import (
    FeatureFlagOperationDisabled,
    FeatureFlagStoreUnavailable,
)

try:
    from fastapi import APIRouter, Depends, HTTPException, Request, status
    from pydantic import BaseModel, ConfigDict, Field
except ModuleNotFoundError:  # pragma: no cover
    APIRouter = None  # type: ignore[assignment]
else:
    from apps.api.app.routes._native_request_owner import (
        native_audit_actor,
        native_audit_metadata,
        native_response,
    )
    from modules.netplan.application import (
        NetPlanApprovalError,
        NetPlanNotFoundError,
        NetPlanProductionExecutor,
        NetPlanService,
    )
    from modules.netplan.application.production import (
        NetPlanSolverUnavailableError,
        require_production_input_lineage,
    )
    from modules.netplan.infrastructure import InMemoryNetPlanRepository
    from solver.netplan import ManagementApprovalReceiptVerifier, NetPlanConstraints

    logger = logging.getLogger("oday-api.netplan")


    class NetPlanScenarioPayload(BaseModel):
        tenant_id: str = Field(min_length=1)
        scenario_name: str = Field(min_length=1)
        planning_horizon: str = Field(min_length=1)
        constraints: dict[str, Any]
        existing_stores: list[dict[str, Any]] = Field(default_factory=list)
        candidate_sites: list[dict[str, Any]] = Field(default_factory=list)
        scenario_id: str | None = None
        created_at: str | None = None


    class NetPlanUpdateScenarioPayload(BaseModel):
        scenario_name: str | None = None
        planning_horizon: str | None = None
        constraints: dict[str, Any] | None = None
        existing_stores: list[dict[str, Any]] | None = None
        candidate_sites: list[dict[str, Any]] | None = None


    class NetPlanActorPayload(BaseModel):
        actor: str = Field(default="system", min_length=1)
        reason: str = ""
        occurred_at: str | None = None


    class NetPlanSolvePayload(BaseModel):
        actor: str = Field(default="system", min_length=1)
        reason: str = "netplan constrained network solve"
        solved_at: str | None = None
        alternative_limit: int = Field(default=3, ge=1, le=20)


    class NetPlanDecisionPayload(BaseModel):
        model_config = ConfigDict(extra="forbid")

        actor_id: str = Field(min_length=1)
        reason: str = Field(min_length=1)
        decision: str = "approved"
        approval_receipt_id: str = ""
        decided_at: str | None = None


    class NetPlanExecutionPayload(BaseModel):
        executed_by: str = Field(default="system", min_length=1)
        executed_at: str | None = None


    class NetPlanOutcomePayload(BaseModel):
        actual_gross_margin: float
        actor: str = Field(default="system", min_length=1)
        observed_at: str | None = None
        source_snapshot_ids: list[str] = Field(default_factory=list)


    def create_netplan_router(
        *,
        repository: InMemoryNetPlanRepository | None = None,
        audit_log: InMemoryAuditLog | None = None,
        production_executor: NetPlanProductionExecutor | None = None,
        approval_verifier: ManagementApprovalReceiptVerifier | None = None,
        policy_repository: Any = None,
        runtime_mode: str | None = None,
        feature_flags: Any | None = None,
        job_queue: Any | None = None,
        request_owner: Any | None = None,
    ) -> APIRouter:
        from apps.api.app.routes._common import runtime_binding_guard
        from apps.api.oday_api.security.dependencies import build_engine, require_permission
        from shared.auth import Action

        production_required = production_execution_required(runtime_mode)
        active_repository = (
            repository
            if production_required
            else repository or InMemoryNetPlanRepository()
        )
        composition_error: ProductionExecutionConfigurationError | None = None
        try:
            service = NetPlanService(
                repository=active_repository,
                production_executor=production_executor,
                approval_verifier=approval_verifier,
                policy_repository=policy_repository,
                runtime_mode=runtime_mode,
                feature_flags=feature_flags, job_queue=job_queue,
            )
        except ProductionExecutionConfigurationError as exc:
            composition_error = exc
            service = None
        active_audit_log = audit_log or InMemoryAuditLog()
        authz_engine = build_engine(audit_log=active_audit_log)


        def permission(action):
            return (request_owner.permission(action) if request_owner is not None else
                    require_permission("netplan", action, engine=authz_engine))

        @contextmanager
        def owned_service(request, action, body=None):
            if request_owner is None:
                # Existing standalone native embedders are an engineering lane.
                # They cannot become a live HTTP owner through environment drift.
                if production_required or live_data_required():
                    raise HTTPException(503, "NATIVE_REQUEST_OWNER_REQUIRED")
                yield service
                return
            with request_owner.operation(request, action, body) as owner:
                yield native_owned_service(owner, production_executor=production_executor,
                    approval_verifier=approval_verifier, policy_repository=policy_repository,
                    runtime_mode=runtime_mode, feature_flags=feature_flags, job_queue=job_queue)

        require_runtime_binding = runtime_binding_guard(composition_error)

        router = APIRouter(
            prefix="/netplan",
            tags=["netplan"],
            dependencies=[Depends(require_runtime_binding)],
        )

        @router.post("/scenarios", status_code=status.HTTP_201_CREATED, dependencies=[Depends(permission(Action.CREATE))])
        def create_scenario(body: NetPlanScenarioPayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.CREATE, body) as service:
                if service.production_required:
                    # The production solve refuses options without source
                    # lineage; a caller-supplied scenario that can never be
                    # solved is refused before saving. Area-draft materialize
                    # deliberately hands over an identifier-only DRAFT and is
                    # still held to the same rule when it is solved.
                    try:
                        require_production_input_lineage(
                            existing_stores=body.existing_stores,
                            candidate_sites=body.candidate_sites,
                        )
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=str(exc),
                        ) from exc
                return create_native_scenario(service, body, request, active_audit_log)

        @router.put("/scenarios/{scenario_id}", dependencies=[Depends(permission(Action.CREATE))])
        def update_scenario(scenario_id: str, body: NetPlanUpdateScenarioPayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.CREATE, body) as service:
                try:
                    if service.production_required:
                        # Same lineage rule as create and the production solve,
                        # applied to the entity options this update replaces.
                        require_production_input_lineage(
                            existing_stores=body.existing_stores,
                            candidate_sites=body.candidate_sites,
                            allow_empty=True,
                        )
                    scenario = service.update_scenario(
                        scenario_id,
                        scenario_name=body.scenario_name,
                        planning_horizon=body.planning_horizon,
                        constraints=NetPlanConstraints.from_mapping(body.constraints) if body.constraints is not None else None,
                        existing_stores=body.existing_stores,
                        candidate_sites=body.candidate_sites,
                    )
                except (NetPlanNotFoundError, ValueError) as exc:
                    status_code = (
                        status.HTTP_404_NOT_FOUND
                        if isinstance(exc, NetPlanNotFoundError)
                        else status.HTTP_422_UNPROCESSABLE_ENTITY
                    )
                    raise HTTPException(status_code=status_code, detail=str(exc)) from exc
                payload = scenario.to_dict()
                payload["audit_event_id"] = _record_audit(
                    active_audit_log,
                    request,
                    event_type="netplan.scenario_updated.v1",
                    actor="system",
                    action="update_scenario",
                    resource=f"netplan/scenarios/{scenario.scenario_id}",
                    outcome="updated",
                    metadata={"tenant_id": scenario.tenant_id},
                )
                return native_response(request, payload)

        @router.get("/scenarios", dependencies=[Depends(permission(Action.VIEW))])
        def list_scenarios(request: Request) -> dict[str, Any]:
            with owned_service(request, Action.VIEW) as service:
                scenarios = service.repository.list_scenarios()
                return native_response(request, {"items": [scenario.to_dict() for scenario in scenarios], "count": len(scenarios)})

        @router.get("/scenarios/{scenario_id}", dependencies=[Depends(permission(Action.VIEW))])
        def get_scenario(scenario_id: str, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.VIEW) as service:
                scenario = service.repository.get_scenario(scenario_id)
                if scenario is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="scenario not found")
                return native_response(request, _scenario_detail(service, scenario_id, scenario.to_dict()))

        @router.post("/scenarios/{scenario_id}/solve", dependencies=[Depends(permission(Action.EXECUTE))])
        def solve(scenario_id: str, body: NetPlanSolvePayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.EXECUTE, body) as service:
                return native_response(request, _run(
                    lambda: service.solve(
                        scenario_id,
                        actor=body.actor,
                        reason=body.reason,
                        solved_at=_parse_time(body.solved_at),
                        alternative_limit=body.alternative_limit,
                    ),
                    active_audit_log,
                    request,
                    "netplan.solved.v1",
                    body.actor,
                    "run_solver",
                    f"netplan/scenarios/{scenario_id}/solve",
                    scenario_id,
                ))

        @router.post("/scenarios/{scenario_id}/submit", dependencies=[Depends(permission(Action.CREATE))])
        def submit(scenario_id: str, body: NetPlanActorPayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.CREATE, body) as service:
                return native_response(request, _run(
                    lambda: service.submit_for_approval(
                        scenario_id,
                        actor=body.actor,
                        reason=body.reason or "submitted for network planning approval",
                        occurred_at=_parse_time(body.occurred_at),
                    ),
                    active_audit_log,
                    request,
                    "netplan.submitted.v1",
                    body.actor,
                    "submit",
                    f"netplan/scenarios/{scenario_id}/submit",
                    scenario_id,
                ))

        @router.post("/scenarios/{scenario_id}/decide", dependencies=[Depends(permission(Action.APPROVE))])
        def decide(scenario_id: str, body: NetPlanDecisionPayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.APPROVE, body) as service:
                return native_response(request, _run(
                    lambda: service.decide(
                        scenario_id,
                        actor_id=body.actor_id,
                        reason=body.reason,
                        decision=body.decision,
                        approval_receipt_id=body.approval_receipt_id,
                        decided_at=_parse_time(body.decided_at),
                    ),
                    active_audit_log,
                    request,
                    "netplan.approved.v1" if body.decision.lower() == "approved" else "netplan.rejected.v1",
                    body.actor_id,
                    body.decision.lower(),
                    f"netplan/scenarios/{scenario_id}/decide",
                    scenario_id,
                ))

        @router.post("/scenarios/{scenario_id}/execute", dependencies=[Depends(permission(Action.EXECUTE))])
        def execute(
            scenario_id: str, body: NetPlanExecutionPayload, request: Request
        ) -> dict[str, Any]:
            with owned_service(request, Action.EXECUTE, body) as service:
                return native_response(request, _run(
                    lambda: service.execute(
                        scenario_id,
                        executed_by=body.executed_by,
                        executed_at=_parse_time(body.executed_at),
                    ),
                    active_audit_log,
                    request,
                    "netplan.executed.v1",
                    body.executed_by,
                    "execute",
                    f"netplan/scenarios/{scenario_id}/execute",
                    scenario_id,
                ))

        @router.post("/scenarios/{scenario_id}/outcomes", dependencies=[Depends(permission(Action.EXECUTE))])
        def record_outcome(
            scenario_id: str, body: NetPlanOutcomePayload, request: Request
        ) -> dict[str, Any]:
            with owned_service(request, Action.EXECUTE, body) as service:
                return native_response(request, _run(
                    lambda: service.record_outcome(
                        scenario_id,
                        actual_gross_margin=body.actual_gross_margin,
                        observed_at=_parse_time(body.observed_at),
                        source_snapshot_ids=body.source_snapshot_ids,
                        actor=body.actor,
                    ),
                    active_audit_log,
                    request,
                    "netplan.outcome_observed.v1",
                    body.actor,
                    "record_outcome",
                    f"netplan/scenarios/{scenario_id}/outcomes",
                    scenario_id,
                ))

        @router.post("/scenarios/{scenario_id}/close", dependencies=[Depends(permission(Action.EXECUTE))])
        def close(scenario_id: str, body: NetPlanActorPayload, request: Request) -> dict[str, Any]:
            with owned_service(request, Action.EXECUTE, body) as service:
                return native_response(request, _run(
                    lambda: service.close(
                        scenario_id,
                        actor=body.actor,
                        reason=body.reason or "netplan outcome written to label registry",
                        occurred_at=_parse_time(body.occurred_at),
                    ),
                    active_audit_log,
                    request,
                    "netplan.closed.v1",
                    body.actor,
                    "close",
                    f"netplan/scenarios/{scenario_id}/close",
                    scenario_id,
                ))

        return router


    def native_owned_service(owner, *, production_executor=None, approval_verifier=None,
                             policy_repository=None, runtime_mode=None, feature_flags=None,
                             job_queue=None) -> NetPlanService:
        """Bind the original native service to one admitted request owner.

        The native routes and the Operator area materialization share this
        exact binding: the owner's scoped repository view and its outcome
        registry. No other repository, partition or default owner is used.
        """
        try:
            return NetPlanService(repository=owner.repository, production_executor=production_executor,
                approval_verifier=approval_verifier, policy_repository=policy_repository,
                runtime_mode=runtime_mode, feature_flags=feature_flags, job_queue=job_queue,
                outcome_tracker=owner.outcome_registry())
        except ProductionExecutionConfigurationError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc


    def create_native_scenario(
        service: NetPlanService, body: NetPlanScenarioPayload, request: Request, audit_log: Any,
    ) -> dict[str, Any]:
        """Original native DRAFT creation and its creator audit event.

        Callers must already hold the request owner's CREATE operation and
        have pinned/admitted ``body`` (tenant, actor, existing id, parents).
        """
        try:
            scenario = service.create_scenario(
                tenant_id=body.tenant_id,
                scenario_name=body.scenario_name,
                planning_horizon=body.planning_horizon,
                constraints=NetPlanConstraints.from_mapping(body.constraints),
                existing_stores=body.existing_stores,
                candidate_sites=body.candidate_sites,
                scenario_id=body.scenario_id,
                correlation_id=request.state.correlation_id,
                created_at=_parse_time(body.created_at),
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
        payload = scenario.to_dict()
        payload["audit_event_id"] = _record_audit(
            audit_log,
            request,
            event_type="netplan.scenario_created.v1",
            actor="system",
            action="create_scenario",
            resource=f"netplan/scenarios/{scenario.scenario_id}",
            outcome="created",
            metadata={"tenant_id": scenario.tenant_id},
        )
        return native_response(request, payload)


    def _scenario_detail(
        service: NetPlanService, scenario_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        solve = service.repository.get_solve(scenario_id)
        execution = service.repository.get_execution(scenario_id)
        outcome = service.repository.get_outcome(scenario_id)
        if solve:
            scenario = service.repository.get_scenario(scenario_id)
            solve_dict = solve.to_dict()
            solve_dict["is_stale"] = solve.is_stale(scenario) if scenario else False
            payload["solve"] = solve_dict
        else:
            payload["solve"] = None
        payload["approvals"] = [
            approval.to_dict() for approval in service.repository.list_approvals(scenario_id)
        ]
        # Server-owned read-only disclosure prerequisite; no solve, receipt
        # verification, acknowledgement write, transition or provider probe.
        payload["approval_disclosure_readiness"] = service.inspect_approval_disclosure(scenario_id)
        payload["execution"] = execution.to_dict() if execution else None
        payload["outcome"] = outcome.to_dict() if outcome else None
        return payload


    def _run(
        action: Any,
        audit_log: InMemoryAuditLog,
        request: Request,
        event_type: str,
        actor: str,
        audit_action: str,
        resource: str,
        scenario_id: str,
    ) -> dict[str, Any]:
        try:
            result = action()
        except FeatureFlagOperationDisabled as exc:
            raise HTTPException(status_code=403, detail="FEATURE_FLAG_DISABLED") from exc
        except FeatureFlagStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail="FEATURE_FLAG_STORE_UNAVAILABLE") from exc
        except NetPlanNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (NetPlanApprovalError, ValueError) as exc:
            # Includes NetPlanProductionInputError: the production contract
            # refused the scenario (lineage, undeclared resource, lease, zone).
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
        except NetPlanSolverUnavailableError as exc:
            correlation_id = getattr(request.state, "correlation_id", None) or "unknown"
            logger.error(
                "NetPlan solver runtime unavailable (scenario_id=%s, correlation_id=%s): %s",
                scenario_id,
                correlation_id,
                exc,
                exc_info=exc,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": exc.code,
                    "message": str(exc),
                    "correlation_id": correlation_id,
                },
            ) from exc
        except RuntimeError as exc:
            correlation_id = getattr(request.state, "correlation_id", None) or "unknown"
            logger.exception(
                "Unexpected runtime error during NetPlan operation (scenario_id=%s, correlation_id=%s): %s",
                scenario_id,
                correlation_id,
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"NetPlan execution failed; correlation_id={correlation_id}",
            ) from exc
        event_id = _record_audit(
            audit_log,
            request,
            event_type=event_type,
            actor=actor,
            action=audit_action,
            resource=resource,
            outcome="accepted",
            metadata={"scenario_id": scenario_id},
        )
        payload = result.to_dict()
        payload["audit_event_id"] = event_id
        payload["correlation_id"] = request.state.correlation_id
        return payload


    def _record_audit(
        audit_log: InMemoryAuditLog,
        request: Request,
        *,
        event_type: str,
        actor: str,
        action: str,
        resource: str,
        outcome: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        return audit_log.record(
            AuditEvent(
                event_type=event_type,
                actor=native_audit_actor(request, actor),
                action=action,
                resource=resource,
                outcome=outcome,
                correlation_id=request.state.correlation_id,
                metadata=native_audit_metadata(request, metadata),
            )
        ).event_id


    def _parse_time(value: str | None) -> datetime | None:
        if not value:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed


    __all__ = [
        "NetPlanDecisionPayload",
        "NetPlanScenarioPayload",
        "NetPlanUpdateScenarioPayload",
        "create_native_scenario",
        "create_netplan_router",
        "native_owned_service",
    ]
