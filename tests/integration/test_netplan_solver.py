"""Integration tests for NetPlan (ODP-R5-002).

Acceptance focus:

* scenario builder produces discrete OPEN/KEEP/IMPROVE/MOVE/EXIT action domains
* solver enforces hard constraints and returns alternatives
* infeasible scenarios include structured diagnosis without auto-relaxing limits
* lifecycle records approval, execution, outcome, and status history
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.netplan import (
    BUSINESS_UAT_UNVERIFIED,
    BUSINESS_UAT_VERIFIED,
    GOVERNED_DISABLED,
    GOVERNED_ENABLED,
    ApprovalRecord,
    CandidateSiteInput,
    ExistingStoreInput,
    FixedManagementApprovalReceiptVerifier,
    InMemoryNetPlanRepository,
    InvalidNetPlanTransitionError,
    ManagementApprovalExpectation,
    ManagementApprovalReceipt,
    ManagementApprovalVerification,
    ManagementBaselineInput,
    NetPlanApprovalError,
    NetPlanScenarioStatus,
    NetPlanService,
    ScenarioBuildRequest,
    build_scenario_options,
    compare_solver_against_management_baseline,
    compute_solver_problem_hash,
    run_netplan_solver_batch,
)
from shared.auth import Role
from shared.governance import (
    InMemoryDecisionPolicyRepository,
    default_netplan_disclosure_policy,
)
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.repositories import DurableNetPlanRepository
from solver.netplan import (
    NETPLAN_POLICY_VERSION,
    STATUS_FEASIBLE,
    STATUS_INFEASIBLE,
    STATUS_OPTIMAL,
    ActionOption,
    InfeasibilityDiagnosis,
    LeaseAdmissibilityResult,
    LeaseAdmissibilityStatus,
    NetPlanConstraints,
    NetworkAction,
    NetworkPlanSolveResult,
    canonical_sha256,
    solve_network_plan,
    validate_network_plan_solve_result,
)
from tests.integration._authz import auth_headers
from tests.integration._operation_flag_fixtures import (
    NETPLAN_MOVE_EXIT_FLAG,
    enable_operation_flag,
    new_operation_flags,
)
from tests.integration.test_native_avm_netplan_request_owner import (
    STORE as OWNED_STORE,
)
from tests.integration.test_native_avm_netplan_request_owner import (
    TENANT as OWNER_TENANT,
)
from tests.integration.test_native_avm_netplan_request_owner import (
    case as native_owner,  # noqa: F401  -- pytest fixture
)
from tests.integration.test_native_avm_netplan_request_owner import (
    headers as owner_headers,
)

MOMENT = datetime(2026, 6, 28, 9, 0, tzinfo=UTC)
APPROVAL_SOURCE = "management-approval-system"
APPROVAL_PRINCIPAL = "principal://network-strategy-director"
APPROVAL_ROLE = "network-planning-authority"
# The tenant every scenario in this file is created under; the lifecycle
# disclosure fixture is registered for it.
NETPLAN_TENANT_ID = "tenant-1"


def _stores() -> tuple[ExistingStoreInput, ...]:
    return (
        ExistingStoreInput(
            store_id="store-001",
            baseline_gross_margin=500_000,
            improve_gross_margin_uplift=90_000,
            improve_cost=140_000,
            move_gross_margin_uplift=120_000,
            move_cost=260_000,
            keep_risk=0.10,
            improve_risk=0.18,
            move_risk=0.34,
            source_snapshot_ids=("network-store-001",),
        ),
        ExistingStoreInput(
            store_id="store-002",
            baseline_gross_margin=350_000,
            improve_gross_margin_uplift=40_000,
            improve_cost=80_000,
            move_gross_margin_uplift=55_000,
            move_cost=180_000,
            keep_risk=0.12,
            improve_risk=0.16,
            move_risk=0.30,
            source_snapshot_ids=("network-store-002",),
        ),
    )


def _sites() -> tuple[CandidateSiteInput, ...]:
    return (
        CandidateSiteInput(
            candidate_site_id="candidate-a",
            expected_gross_margin=260_000,
            open_cost=190_000,
            risk_score=0.22,
            source_snapshot_ids=("sitescore-candidate-a",),
        ),
        CandidateSiteInput(
            candidate_site_id="candidate-b",
            expected_gross_margin=210_000,
            open_cost=150_000,
            risk_score=0.19,
            source_snapshot_ids=("sitescore-candidate-b",),
        ),
    )


def _constraints(**overrides: object) -> NetPlanConstraints:
    values = {
        "max_budget": 420_000,
        "min_expected_gross_margin": 1_100_000,
        "min_capacity_delta": 1,
        "max_average_risk": 0.22,
        "min_action_counts": {NetworkAction.OPEN: 1},
        "max_action_counts": {NetworkAction.MOVE: 1, NetworkAction.EXIT: 0},
    }
    values.update(overrides)
    return NetPlanConstraints(**values)


def _management_baseline(
    *,
    actions_by_entity: dict[str, NetworkAction] | None = None,
    receipt_id: str = "receipt-netplan-2026q3-001",
    baseline_id: str = "baseline-netplan-2026q3",
    baseline_name: str = "2026 Q3 management baseline",
    scenario_id: str = "scenario-netplan-2026q3",
    source_snapshot_ids: tuple[str, ...] = (
        "network-store-001",
        "network-store-002",
        "sitescore-candidate-a",
        "sitescore-candidate-b",
    ),
    scope: str = "tenant:tenant-1",
    release_id: str = "2026Q3",
) -> ManagementBaselineInput:
    return ManagementBaselineInput(
        baseline_id=baseline_id,
        baseline_name=baseline_name,
        scenario_id=scenario_id,
        actions_by_entity=actions_by_entity
        or {
            "store-001": NetworkAction.IMPROVE,
            "store-002": NetworkAction.KEEP,
            "candidate-a": NetworkAction.OPEN,
            "candidate-b": NetworkAction.KEEP,
        },
        approval_receipt_id=receipt_id,
        source_snapshot_ids=source_snapshot_ids,
        scope=scope,
        release_id=release_id,
    )


def _approval_receipt(
    baseline: ManagementBaselineInput,
    options: dict[str, tuple],
    constraints: NetPlanConstraints,
    *,
    alternative_limit: int = 3,
    **changes: object,
) -> ManagementApprovalReceipt:
    receipt = ManagementApprovalReceipt(
        receipt_id=baseline.approval_receipt_id,
        source_system=APPROVAL_SOURCE,
        principal_id=APPROVAL_PRINCIPAL,
        principal_role=APPROVAL_ROLE,
        decision="APPROVED",
        approval_reference_id="APR-NETPLAN-2026Q3-001",
        issued_at="2026-06-01T00:00:00Z",
        expires_at="2026-08-01T00:00:00Z",
        scenario_id=baseline.scenario_id,
        baseline_id=baseline.baseline_id,
        baseline_name=baseline.baseline_name,
        scope=baseline.scope,
        release_id=baseline.release_id,
        policy_version=constraints.policy_version,
        actions_by_entity=baseline.actions_by_entity,
        source_snapshot_ids=baseline.source_snapshot_ids,
        baseline_content_hash=baseline.compute_canonical_hash(constraints=constraints),
        solver_problem_hash=compute_solver_problem_hash(
            options,
            constraints,
            100_000.0,
            alternative_limit,
        ),
        receipt_hash="",
    )
    receipt = replace(receipt, **changes)
    if "receipt_hash" not in changes:
        receipt = replace(receipt, receipt_hash=receipt.compute_receipt_hash())
    return receipt


def _lifecycle_policy_repository() -> InMemoryDecisionPolicyRepository:
    """Use the shipped disclosure contract while covering the old test date."""
    base = default_netplan_disclosure_policy(NETPLAN_TENANT_ID)
    return InMemoryDecisionPolicyRepository(
        [
            replace(
                base,
                effective_from=datetime(2020, 1, 1, tzinfo=UTC),
                change_reason="lifecycle fixture: use the shipped disclosure contract",
            )
        ]
    )


def _lifecycle_options() -> dict[str, tuple[ActionOption, ...]]:
    """Add explicit resource declarations to the legacy lifecycle inputs."""
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    return {
        entity_id: tuple(
            replace(
                option,
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
                dilution_zone_id=(
                    "lifecycle-zone"
                    if option.action is NetworkAction.OPEN
                    else option.dilution_zone_id
                ),
            )
            for option in entity_options
        )
        for entity_id, entity_options in options.items()
    }


def _lifecycle_constraints() -> NetPlanConstraints:
    """Bind every solver-expressible class; LEASE/SEQUENCING need an ack."""
    return replace(
        _constraints(),
        max_construction_days=1000.0,
        max_equipment_units=1000.0,
        max_labour_headcount=1000.0,
        min_coverage_delta=0.0,
        max_open_per_dilution_zone=2,
    )


def _approval_verifier(
    receipt: ManagementApprovalReceipt,
    *,
    source_system: str = APPROVAL_SOURCE,
    principal_id: str = APPROVAL_PRINCIPAL,
    principal_role: str = APPROVAL_ROLE,
    clock: datetime = MOMENT,
) -> FixedManagementApprovalReceiptVerifier:
    return FixedManagementApprovalReceiptVerifier(
        receipts={receipt.receipt_id: receipt},
        source_system=source_system,
        principal_id=principal_id,
        principal_role=principal_role,
        clock=lambda: clock,
    )


def _compare(
    *,
    options: dict[str, tuple],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    baseline: ManagementBaselineInput,
    receipt: ManagementApprovalReceipt | None = None,
):
    return compare_solver_against_management_baseline(
        options_by_entity=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        approval_verifier=(
            _approval_verifier(receipt)
            if receipt is not None
            else None
        ),
    )


def _pending_authoritative_service(
    *,
    solve_alternative_limit: int = 3,
    receipt_alternative_limit: int = 3,
    submit_for_approval: bool = True,
    acknowledge: bool = True,
) -> tuple[
    InMemoryNetPlanRepository,
    NetPlanService,
    str,
    ManagementApprovalReceipt,
]:
    options = _lifecycle_options()
    constraints = _lifecycle_constraints()
    solved = solve_network_plan(
        options_by_entity=options,
        constraints=constraints,
        alternative_limit=solve_alternative_limit,
    )
    scenario_id = "netplan-lifecycle-verification-001"
    baseline = _management_baseline(
        actions_by_entity={
            action.entity_id: action.action for action in solved.selected_actions
        },
        baseline_id=scenario_id,
        baseline_name="lifecycle verification",
        scenario_id=scenario_id,
        source_snapshot_ids=tuple(
            sorted(
                {
                    snapshot_id
                    for action in solved.selected_actions
                    for snapshot_id in action.source_snapshot_ids
                }
            )
        ),
    )
    authority_receipt = _approval_receipt(
        baseline,
        options,
        constraints,
        alternative_limit=receipt_alternative_limit,
    )
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(
        repository=repository,
        approval_verifier=_approval_verifier(authority_receipt),
        policy_repository=_lifecycle_policy_repository(),
    )
    scenario = service.create_scenario(
        tenant_id=NETPLAN_TENANT_ID,
        scenario_name=baseline.baseline_name,
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=constraints,
        scenario_id=scenario_id,
        correlation_id="corr-lifecycle-verification",
        created_at=MOMENT,
    )
    repository.save_scenario(replace(scenario, options_by_entity=options))
    service.solve(
        scenario.scenario_id,
        solved_at=MOMENT,
        alternative_limit=solve_alternative_limit,
    )
    if acknowledge:
        service.acknowledge_unmodelled_constraints(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="lease pipeline confirmed offline; Q3 build order agreed with construction",
            acknowledged_classes=("LEASE", "SEQUENCING"),
            approval_receipt_id=authority_receipt.receipt_id,
            acknowledged_at=MOMENT,
        )
    if submit_for_approval:
        service.submit_for_approval(
            scenario.scenario_id,
            actor="network-planner",
            occurred_at=MOMENT,
        )
    return repository, service, scenario.scenario_id, authority_receipt


def _forge_lifecycle_result(
    result: NetworkPlanSolveResult,
    mutation: str,
) -> NetworkPlanSolveResult:
    if mutation == "solver_status":
        return replace(result, solver_status=STATUS_FEASIBLE)
    if mutation == "infeasible":
        return replace(result, infeasible=True)
    if mutation == "objective_value":
        return replace(result, objective_value=result.objective_value + 1.0)
    if mutation == "expected_gross_margin":
        return replace(
            result,
            expected_gross_margin=result.expected_gross_margin + 1.0,
        )
    if mutation == "budget_usage":
        return replace(result, budget_usage=result.budget_usage + 1.0)
    if mutation == "average_risk":
        return replace(result, average_risk=result.average_risk + 0.01)
    if mutation == "capacity_delta":
        return replace(result, capacity_delta=result.capacity_delta + 1)
    if mutation == "action_counts":
        forged_counts = dict(result.action_counts)
        forged_counts[NetworkAction.OPEN] = forged_counts.get(NetworkAction.OPEN, 0) + 1
        return replace(result, action_counts=forged_counts)
    if mutation == "binding_constraints":
        return replace(
            result,
            binding_constraints=(*result.binding_constraints, "forged_constraint"),
        )
    if mutation == "selected_actions":
        return replace(result, selected_actions=result.alternatives[0].actions)
    if mutation == "alternatives":
        return replace(result, alternatives=())
    if mutation == "diagnostics":
        return replace(
            result,
            diagnostics=(
                InfeasibilityDiagnosis(
                    violated_constraint="forged_constraint",
                    affected_stores=("forged-store",),
                    required_relaxation="forged relaxation",
                    business_impact="forged impact",
                    suggested_action="forged action",
                ),
            ),
        )
    if mutation == "solver_version":
        return replace(result, solver_version="forged-solver")
    raise AssertionError(f"unknown lifecycle mutation: {mutation}")


def test_scenario_builder_and_solver_return_optimal_plan_with_alternatives() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    result = solve_network_plan(options_by_entity=options, constraints=_constraints())

    assert result.solver_status == STATUS_OPTIMAL
    assert result.infeasible is False
    assert result.budget_usage <= 420_000
    assert result.expected_gross_margin >= 1_100_000
    assert result.action_counts[NetworkAction.OPEN] >= 1
    assert result.action_counts.get(NetworkAction.EXIT, 0) == 0
    assert result.alternative_plan_available is True
    assert result.alternatives[0].objective_value <= result.objective_value
    assert all(action.action in set(NetworkAction) for action in result.selected_actions)
    summary = result.to_dict()
    assert summary["alternative_plan_available"] is True
    assert {
        "objective_value",
        "budget_usage",
        "binding_constraints",
        "solver_status",
    } <= summary.keys()


def test_infeasible_scenario_reports_structured_diagnosis_without_relaxing() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    result = solve_network_plan(
        options_by_entity=options,
        constraints=_constraints(max_budget=100_000, min_expected_gross_margin=2_000_000),
    )

    assert result.solver_status == STATUS_INFEASIBLE
    assert result.infeasible is True
    assert result.selected_actions == ()
    diagnosis = [item.to_dict() for item in result.diagnostics]
    assert {item["violated_constraint"] for item in diagnosis} >= {
        "max_budget",
        "min_expected_gross_margin",
    }
    for item in diagnosis:
        assert {
            "violated_constraint",
            "affected_stores",
            "required_relaxation",
            "business_impact",
            "suggested_action",
        } <= item.keys()


def test_service_lifecycle_tracks_approval_execution_and_outcome() -> None:
    options = _lifecycle_options()
    constraints = _lifecycle_constraints()
    solved = solve_network_plan(options_by_entity=options, constraints=constraints)
    approved_plan = _management_baseline(
        actions_by_entity={
            action.entity_id: action.action for action in solved.selected_actions
        },
        baseline_id="netplan-scenario-001",
        baseline_name="2026 Q3 expansion",
        scenario_id="netplan-scenario-001",
        source_snapshot_ids=tuple(
            sorted(
                {
                    snapshot_id
                    for action in solved.selected_actions
                    for snapshot_id in action.source_snapshot_ids
                }
            )
        ),
    )
    authority_receipt = _approval_receipt(approved_plan, options, constraints)
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(
        repository=repository,
        approval_verifier=_approval_verifier(authority_receipt),
        policy_repository=_lifecycle_policy_repository(),
    )
    scenario = service.create_scenario(
        tenant_id=NETPLAN_TENANT_ID,
        scenario_name="2026 Q3 expansion",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=constraints,
        scenario_id="netplan-scenario-001",
        correlation_id="corr-netplan-1",
        created_at=MOMENT,
    )
    repository.save_scenario(replace(scenario, options_by_entity=options))

    solve = service.solve(scenario.scenario_id, solved_at=MOMENT)
    assert solve.result.solver_status == STATUS_OPTIMAL
    service.acknowledge_unmodelled_constraints(
        scenario.scenario_id,
        actor_id=APPROVAL_PRINCIPAL,
        reason="lease pipeline confirmed offline; Q3 build order agreed with construction",
        acknowledged_classes=("LEASE", "SEQUENCING"),
        approval_receipt_id=authority_receipt.receipt_id,
        acknowledged_at=MOMENT,
    )
    service.submit_for_approval(scenario.scenario_id, actor="network-planner", occurred_at=MOMENT)
    # Only an actual selected MOVE/EXIT needs this explicit go-live premise.
    # An unselected MOVE option or a KEEP/OPEN/IMPROVE solve stays disabled.
    if any(action.action in {NetworkAction.MOVE, NetworkAction.EXIT}
           for action in repository.get_solve(scenario.scenario_id).result.selected_actions):
        service.feature_flags, service.job_queue = new_operation_flags()
        enable_operation_flag(service.feature_flags, key=NETPLAN_MOVE_EXIT_FLAG,
                              tenant_id=NETPLAN_TENANT_ID, queue=service.job_queue)
    approval = service.decide(
        scenario.scenario_id,
        actor_id=APPROVAL_PRINCIPAL,
        reason="budget and risk within quarterly policy",
        approval_receipt_id=authority_receipt.receipt_id,
        decided_at=MOMENT,
    )
    assert approval.is_approved is True
    assert approval.authentic_approval_verified is True
    assert approval.policy_version == NETPLAN_POLICY_VERSION
    approval_payload = approval.to_dict()
    assert approval_payload["authority_attestation_id"]
    assert approval_payload["authority_binding_hash"]
    assert approval_payload["authority_verified_at"]
    assert approval_payload["business_uat_status"] == BUSINESS_UAT_VERIFIED
    assert approval_payload["governance_status"] == GOVERNED_ENABLED

    execution = service.execute(scenario.scenario_id, executed_by="ops-runner", executed_at=MOMENT)
    assert len(execution.actions) == len(solve.result.selected_actions)
    outcome = service.record_outcome(
        scenario.scenario_id,
        actual_gross_margin=solve.result.expected_gross_margin + 25_000,
        observed_at=MOMENT,
        source_snapshot_ids=("actuals-2026q3",),
        actor="network-analyst",
    )
    assert outcome.variance == 25_000
    assert outcome.label_registry_payload["label_type"] == "netplan_realized_gross_margin"

    closed = service.close(scenario.scenario_id, actor="network-analyst", occurred_at=MOMENT)
    assert closed.status is NetPlanScenarioStatus.CLOSED
    assert [transition.to_status for transition in closed.status_history] == [
        NetPlanScenarioStatus.SOLVED,
        NetPlanScenarioStatus.PENDING_APPROVAL,
        NetPlanScenarioStatus.APPROVED,
        NetPlanScenarioStatus.EXECUTED,
        NetPlanScenarioStatus.OUTCOME_OBSERVED,
        NetPlanScenarioStatus.CLOSED,
    ]
    assert all(transition.actor and transition.reason for transition in closed.status_history)


@pytest.mark.parametrize("surface", ["service", "api"])
@pytest.mark.parametrize(
    ("mutation", "expected_violation"),
    [
        ("solver_status", "solve_status_mismatch"),
        ("infeasible", "solve_feasibility_flag_mismatch"),
        ("objective_value", "solve_objective_mismatch"),
        ("expected_gross_margin", "solve_expected_gross_margin_mismatch"),
        ("budget_usage", "solve_budget_usage_mismatch"),
        ("average_risk", "solve_average_risk_mismatch"),
        ("capacity_delta", "solve_capacity_delta_mismatch"),
        ("action_counts", "solve_action_counts_mismatch"),
        ("binding_constraints", "solve_binding_constraints_mismatch"),
        ("selected_actions", "solve_objective_mismatch"),
        ("alternatives", "alternative_count_mismatch"),
        ("diagnostics", "feasible_result_has_diagnostics"),
        ("solver_version", "solver_version_mismatch"),
    ],
)
def test_decision_lifecycle_recomputes_every_persisted_solve_field(
    surface: str,
    mutation: str,
    expected_violation: str,
) -> None:
    repository, service, scenario_id, authority_receipt = (
        _pending_authoritative_service()
    )
    solve = repository.get_solve(scenario_id)
    assert solve is not None
    repository.save_solve(
        replace(
            solve,
            result=_forge_lifecycle_result(solve.result, mutation),
        )
    )

    if surface == "service":
        with pytest.raises(NetPlanApprovalError, match=expected_violation):
            service.decide(
                scenario_id,
                actor_id=APPROVAL_PRINCIPAL,
                reason="attempt approval of a mutated solve",
                approval_receipt_id=authority_receipt.receipt_id,
                decided_at=MOMENT,
            )
    else:
        client = TestClient(
            create_app(
                netplan_repository=repository,
                netplan_approval_verifier=_approval_verifier(authority_receipt),
            ),
            headers=auth_headers(Role.EXECUTIVE),
        )
        response = client.post(
            f"/api/v1/netplan/scenarios/{scenario_id}/decide",
            json={
                "actor_id": APPROVAL_PRINCIPAL,
                "reason": "attempt approval of a mutated solve",
                "decision": "approved",
                "approval_receipt_id": authority_receipt.receipt_id,
                "decided_at": MOMENT.isoformat(),
            },
        )
        assert response.status_code == 422
        assert expected_violation in response.json()["detail"]

    assert repository.list_approvals(scenario_id) == []
    scenario = repository.get_scenario(scenario_id)
    assert scenario is not None
    assert scenario.status is NetPlanScenarioStatus.PENDING_APPROVAL


@pytest.mark.parametrize("surface", ["service", "api"])
def test_decision_lifecycle_binds_authoritative_alternative_limit(surface: str) -> None:
    repository, service, scenario_id, authority_receipt = (
        _pending_authoritative_service(
            solve_alternative_limit=1,
            receipt_alternative_limit=3,
            acknowledge=False,
        )
    )
    solve = repository.get_solve(scenario_id)
    assert solve is not None
    assert solve.alternative_limit == 1
    assert solve.to_dict()["alternative_limit"] == 1

    if surface == "service":
        with pytest.raises(
            NetPlanApprovalError,
            match="approval_solver_problem_hash_mismatch",
        ):
            service.decide(
                scenario_id,
                actor_id=APPROVAL_PRINCIPAL,
                reason="attempt approval with mismatched alternative authority",
                approval_receipt_id=authority_receipt.receipt_id,
                decided_at=MOMENT,
            )
    else:
        client = TestClient(
            create_app(
                netplan_repository=repository,
                netplan_approval_verifier=_approval_verifier(authority_receipt),
            ),
            headers=auth_headers(Role.EXECUTIVE),
        )
        response = client.post(
            f"/api/v1/netplan/scenarios/{scenario_id}/decide",
            json={
                "actor_id": APPROVAL_PRINCIPAL,
                "reason": "attempt approval with mismatched alternative authority",
                "decision": "approved",
                "approval_receipt_id": authority_receipt.receipt_id,
                "decided_at": MOMENT.isoformat(),
            },
        )
        assert response.status_code == 422
        assert "approval_solver_problem_hash_mismatch" in response.json()["detail"]

    assert repository.list_approvals(scenario_id) == []


@pytest.mark.parametrize(
    "mutation",
    ["solver_status", "infeasible", "objective_value", "alternatives"],
)
def test_execution_api_revalidates_solve_after_authentic_approval(
    mutation: str,
) -> None:
    repository, service, scenario_id, authority_receipt = (
        _pending_authoritative_service()
    )
    # Only an actual selected MOVE/EXIT needs this explicit go-live premise.
    # An unselected MOVE option or a KEEP/OPEN/IMPROVE solve stays disabled.
    if any(action.action in {NetworkAction.MOVE, NetworkAction.EXIT}
           for action in repository.get_solve(scenario_id).result.selected_actions):
        service.feature_flags, service.job_queue = new_operation_flags()
        enable_operation_flag(service.feature_flags, key=NETPLAN_MOVE_EXIT_FLAG,
                              tenant_id=NETPLAN_TENANT_ID, queue=service.job_queue)
    approval = service.decide(
        scenario_id,
        actor_id=APPROVAL_PRINCIPAL,
        reason="approve the authentic solve before mutation",
        approval_receipt_id=authority_receipt.receipt_id,
        decided_at=MOMENT,
    )
    assert approval.authentic_approval_verified is True
    solve = repository.get_solve(scenario_id)
    assert solve is not None
    repository.save_solve(
        replace(
            solve,
            result=_forge_lifecycle_result(solve.result, mutation),
        )
    )

    client = TestClient(
        create_app(
            netplan_repository=repository,
            netplan_approval_verifier=_approval_verifier(authority_receipt),
            netplan_policy_repository=_lifecycle_policy_repository(),
        ),
        headers=auth_headers(Role.EXECUTIVE),
    )
    response = client.post(
        f"/api/v1/netplan/scenarios/{scenario_id}/execute",
        json={"executed_by": "ops-runner", "executed_at": MOMENT.isoformat()},
    )

    assert response.status_code == 422
    assert "persisted solve result verification failed" in response.json()["detail"]
    assert repository.get_execution(scenario_id) is None
    scenario = repository.get_scenario(scenario_id)
    assert scenario is not None
    assert scenario.status is NetPlanScenarioStatus.APPROVED


@pytest.mark.parametrize("surface", ["service", "api"])
def test_out_of_order_decision_and_execution_leave_no_persisted_records(
    surface: str,
) -> None:
    repository, service, scenario_id, authority_receipt = (
        _pending_authoritative_service(submit_for_approval=False)
    )
    client = TestClient(
        create_app(
            netplan_repository=repository,
            netplan_approval_verifier=_approval_verifier(authority_receipt),
            netplan_policy_repository=_lifecycle_policy_repository(),
        ),
        headers=auth_headers(Role.EXECUTIVE),
    )
    decision = {
        "actor_id": APPROVAL_PRINCIPAL,
        "reason": "attempt approval before submission",
        "decision": "approved",
        "approval_receipt_id": authority_receipt.receipt_id,
        "decided_at": MOMENT.isoformat(),
    }

    if surface == "service":
        with pytest.raises(InvalidNetPlanTransitionError, match="solved to approved"):
            service.decide(
                scenario_id,
                actor_id=decision["actor_id"],
                reason=decision["reason"],
                decision=decision["decision"],
                approval_receipt_id=decision["approval_receipt_id"],
                decided_at=MOMENT,
            )
        service.submit_for_approval(
            scenario_id,
            actor="network-planner",
            occurred_at=MOMENT,
        )
        with pytest.raises(NetPlanApprovalError, match="authentic management approval"):
            service.execute(
                scenario_id,
                executed_by="ops-runner",
                executed_at=MOMENT,
            )
    else:
        decide_response = client.post(
            f"/api/v1/netplan/scenarios/{scenario_id}/decide",
            json=decision,
        )
        assert decide_response.status_code == 422
        assert "solved to approved" in decide_response.json()["detail"]

        submit_response = client.post(
            f"/api/v1/netplan/scenarios/{scenario_id}/submit",
            json={"actor": "network-planner", "occurred_at": MOMENT.isoformat()},
        )
        assert submit_response.status_code == 200
        execute_response = client.post(
            f"/api/v1/netplan/scenarios/{scenario_id}/execute",
            json={"executed_by": "ops-runner", "executed_at": MOMENT.isoformat()},
        )
        assert execute_response.status_code == 422
        assert "authentic management approval" in execute_response.json()["detail"]

    assert repository.list_approvals(scenario_id) == []
    assert repository.get_execution(scenario_id) is None
    scenario = repository.get_scenario(scenario_id)
    assert scenario is not None
    assert scenario.status is NetPlanScenarioStatus.PENDING_APPROVAL


def test_backdated_decision_cannot_revive_an_expired_authority_receipt() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solved = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline(
        actions_by_entity={action.entity_id: action.action for action in solved.selected_actions},
        baseline_id="netplan-expiry-001",
        baseline_name="expiry authority clock",
        scenario_id="netplan-expiry-001",
        source_snapshot_ids=tuple(
            sorted(
                {
                    snapshot_id
                    for action in solved.selected_actions
                    for snapshot_id in action.source_snapshot_ids
                }
            )
        ),
    )
    expired_receipt = _approval_receipt(
        baseline,
        options,
        constraints,
        expires_at="2026-06-20T00:00:00Z",
    )
    service = NetPlanService(approval_verifier=_approval_verifier(expired_receipt))
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name=baseline.baseline_name,
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=constraints,
        scenario_id=baseline.scenario_id,
        correlation_id="corr-authority-clock",
        created_at=MOMENT,
    )
    service.solve(scenario.scenario_id, solved_at=MOMENT)
    service.submit_for_approval(scenario.scenario_id, occurred_at=MOMENT)

    with pytest.raises(NetPlanApprovalError, match="approval_expired"):
        service.decide(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="caller attempts to backdate evaluation",
            approval_receipt_id=expired_receipt.receipt_id,
            decided_at=datetime(2026, 6, 10, tzinfo=UTC),
        )

    persisted = service.repository.get_scenario(scenario.scenario_id)
    assert persisted is not None
    assert persisted.status is NetPlanScenarioStatus.PENDING_APPROVAL


def test_infeasible_scenario_cannot_skip_to_approval() -> None:
    service = NetPlanService()
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="impossible",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(max_budget=1),
        scenario_id="netplan-scenario-infeasible",
        correlation_id="corr-netplan-bad",
    )
    solve = service.solve(scenario.scenario_id)
    assert solve.result.infeasible is True

    with pytest.raises(InvalidNetPlanTransitionError):
        service.submit_for_approval(scenario.scenario_id)


def test_batch_worker_solves_multiple_scenarios_and_persists_results() -> None:
    repository = InMemoryNetPlanRepository()
    result = run_netplan_solver_batch(
        requests=[
            ScenarioBuildRequest(
                tenant_id="tenant-1",
                scenario_name="batch solve",
                planning_horizon="2026Q3",
                existing_stores=_stores(),
                candidate_sites=_sites(),
                constraints=_constraints(),
                scenario_id="netplan-batch-001",
                correlation_id="corr-batch-1",
            )
        ],
        job_id="netplan-job-1",
        solved_at=MOMENT,
        repository=repository,
    )

    assert result.status == "succeeded"
    assert result.to_dict()["scenarios"][0]["solve"]["result"]["solver_status"] == STATUS_OPTIMAL
    assert repository.get_scenario("netplan-batch-001").status is NetPlanScenarioStatus.SOLVED


def test_management_baseline_comparison_deterministic_proof() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.baseline_id == "baseline-netplan-2026q3"
    assert receipt.baseline_feasible is True
    assert receipt.superior_or_equal is True
    assert receipt.approval_verified is True
    assert receipt.baseline_objective_value is not None
    assert receipt.solver_objective_value >= receipt.baseline_objective_value
    assert receipt.objective_gain_over_baseline is not None
    assert receipt.objective_gain_over_baseline >= 0.0
    assert receipt.baseline_canonical_hash != ""
    assert receipt.solver_problem_hash != ""
    assert receipt.solver_result_hash != ""
    assert receipt.scenario_hash != ""
    assert receipt.source_snapshot_hash != ""
    assert receipt.actions_domain_hash != ""
    assert receipt.approval_receipt_hash == authority_receipt.receipt_hash
    assert receipt.comparison_output_hash != ""
    assert receipt.baseline_canonical_hash == baseline.compute_canonical_hash(constraints=constraints)


def test_infeasible_management_baseline_identified_with_violations() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints(
        max_budget=600_000,
        min_capacity_delta=1,
        min_action_counts={NetworkAction.OPEN: 1, NetworkAction.MOVE: 1},
    )
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline(
        actions_by_entity={
            "store-001": NetworkAction.KEEP,
            "store-002": NetworkAction.KEEP,
            "candidate-a": NetworkAction.KEEP,
            "candidate-b": NetworkAction.KEEP,
        },
    )
    authority_receipt = _approval_receipt(baseline, options, constraints)
    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.baseline_feasible is False
    assert receipt.superior_or_equal is False
    assert "min_capacity_delta" in receipt.baseline_constraint_violations
    assert {
        "min_action_counts.OPEN",
        "min_action_counts.MOVE",
    } & set(receipt.baseline_constraint_violations)


def test_missing_authoritative_readback_stays_governed_disabled() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
    )

    assert receipt.baseline_feasible is False
    assert receipt.superior_or_equal is False
    assert receipt.approval_verified is False
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED
    assert "authoritative_approval_verifier_missing" in receipt.baseline_constraint_violations


def test_baseline_extra_entities_domain_mismatch_fails_comparison() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline(
        actions_by_entity={
            "store-001": NetworkAction.KEEP,
            "store-002": NetworkAction.KEEP,
            "candidate-a": NetworkAction.OPEN,
            "candidate-b": NetworkAction.KEEP,
            "extra-store-999": NetworkAction.OPEN,
        },
    )
    authority_receipt = _approval_receipt(baseline, options, constraints)
    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.baseline_feasible is False
    assert receipt.superior_or_equal is False
    assert "extra_baseline_entities" in receipt.baseline_constraint_violations


def test_unbound_solve_result_fails_comparison() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    other_options = build_scenario_options(existing_stores=_stores()[:1])
    other_constraints = NetPlanConstraints(max_budget=500_000)
    other_solve_result = solve_network_plan(options_by_entity=other_options, constraints=other_constraints)
    assert other_solve_result.solver_status == STATUS_OPTIMAL
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=other_solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.baseline_feasible is False
    assert receipt.superior_or_equal is False
    assert "unbound_solve_result_domain" in receipt.baseline_constraint_violations


def test_actor_string_cannot_approve_without_authoritative_readback() -> None:
    service = NetPlanService()
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="test approval auth",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        correlation_id="corr-auth",
    )
    service.solve(scenario.scenario_id)
    service.submit_for_approval(scenario.scenario_id)

    from modules.netplan import NetPlanApprovalError

    with pytest.raises(NetPlanApprovalError) as exc_info:
        service.decide(
            scenario.scenario_id,
            actor_id="Human/Ops:strategy-director:spoofed",
            reason="actor strings are not authentication",
            approval_receipt_id="ANY",
        )
    assert "verifier is not configured" in str(exc_info.value)


def test_self_consistent_caller_receipt_cannot_self_attest_public_approval() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    baseline = _management_baseline()
    caller_receipt = replace(
        _approval_receipt(baseline, options, constraints),
        source_system="caller-source",
        principal_id="caller-principal",
        principal_role="caller-role",
        receipt_hash="",
    )
    caller_receipt = replace(
        caller_receipt,
        receipt_hash=caller_receipt.compute_receipt_hash(),
    )
    caller_verification = ManagementApprovalVerification(
        verified=True,
        receipt=caller_receipt,
        violations=(),
    )
    approval = ApprovalRecord(
        approval_id="caller-approval",
        scenario_id=baseline.scenario_id,
        actor_id=caller_receipt.principal_id,
        decision="approved",
        reason="caller asserts its own authority",
        decided_at=MOMENT,
        policy_version=constraints.policy_version,
        authority_receipt=caller_receipt,
        authority_verification=caller_verification,
        verification_violations=(),
    )

    assert caller_receipt.receipt_hash == caller_receipt.compute_receipt_hash()
    assert approval.authentic_approval_verified is False
    assert approval.to_dict()["business_uat_status"] == BUSINESS_UAT_UNVERIFIED
    assert approval.to_dict()["governance_status"] == GOVERNED_DISABLED


def test_exported_verification_cannot_issue_authority_attestation() -> None:
    """Reproduce the reviewer mutation against the exported result class."""

    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    baseline = _management_baseline()
    caller_receipt = _approval_receipt(baseline, options, constraints)
    expectation = ManagementApprovalExpectation(
        receipt_id=caller_receipt.receipt_id,
        scenario_id=caller_receipt.scenario_id,
        baseline_id=caller_receipt.baseline_id,
        baseline_name=caller_receipt.baseline_name,
        scope=caller_receipt.scope,
        release_id=caller_receipt.release_id,
        policy_version=caller_receipt.policy_version,
        actions_by_entity=caller_receipt.actions_by_entity,
        source_snapshot_ids=caller_receipt.source_snapshot_ids,
        baseline_content_hash=caller_receipt.baseline_content_hash,
        solver_problem_hash=caller_receipt.solver_problem_hash,
    )

    with pytest.raises(AttributeError):
        ManagementApprovalVerification._authority_verified(  # type: ignore[attr-defined]
            receipt=caller_receipt,
            expectation=expectation,
            source_system=caller_receipt.source_system,
            principal_id=caller_receipt.principal_id,
            principal_role=caller_receipt.principal_role,
            verified_at=MOMENT,
        )

    caller_verification = ManagementApprovalVerification(
        verified=True,
        receipt=caller_receipt,
        violations=(),
    )
    approval = ApprovalRecord(
        approval_id="caller-public-issuance",
        scenario_id=caller_receipt.scenario_id,
        actor_id=caller_receipt.principal_id,
        decision="approved",
        reason="caller invokes exported verification class",
        decided_at=MOMENT,
        policy_version=caller_receipt.policy_version,
        authority_receipt=caller_receipt,
        authority_verification=caller_verification,
    )
    payload = approval.to_dict()
    assert caller_verification.authority_attests_receipt(caller_receipt) is False
    assert payload["authentic_approval_verified"] is False
    assert payload["business_uat_status"] == BUSINESS_UAT_UNVERIFIED
    assert payload["governance_status"] == GOVERNED_DISABLED


def test_repository_and_api_serialize_forged_public_approval_as_disabled() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    baseline = _management_baseline(
        baseline_id="netplan-forged-public-001",
        baseline_name="forged public approval boundary",
        scenario_id="netplan-forged-public-001",
    )
    caller_receipt = replace(
        _approval_receipt(baseline, options, constraints),
        source_system="caller-source",
        principal_id="caller-principal",
        principal_role="caller-role",
        receipt_hash="",
    )
    caller_receipt = replace(
        caller_receipt,
        receipt_hash=caller_receipt.compute_receipt_hash(),
    )
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name=baseline.baseline_name,
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=constraints,
        scenario_id=baseline.scenario_id,
        correlation_id="corr-forged-public",
        created_at=MOMENT,
    )
    repository.save_approval(
        ApprovalRecord(
            approval_id="caller-repository-approval",
            scenario_id=scenario.scenario_id,
            actor_id=caller_receipt.principal_id,
            decision="approved",
            reason="direct repository mutation",
            decided_at=MOMENT,
            policy_version=constraints.policy_version,
            authority_receipt=caller_receipt,
            verification_violations=(),
        )
    )

    persisted = repository.list_approvals(scenario.scenario_id)[0].to_dict()
    assert persisted["authentic_approval_verified"] is False
    assert persisted["business_uat_status"] == BUSINESS_UAT_UNVERIFIED
    assert persisted["governance_status"] == GOVERNED_DISABLED

    client = TestClient(
        create_app(netplan_repository=repository),
        headers=auth_headers(Role.EXECUTIVE),
    )
    detail = client.get(f"/api/v1/netplan/scenarios/{scenario.scenario_id}")
    assert detail.status_code == 200
    public_approval = detail.json()["approvals"][0]
    assert public_approval["authentic_approval_verified"] is False
    assert public_approval["business_uat_status"] == BUSINESS_UAT_UNVERIFIED
    assert public_approval["governance_status"] == GOVERNED_DISABLED

    mutation = client.post(
        f"/api/v1/netplan/scenarios/{scenario.scenario_id}/decide",
        json={
            "actor_id": "caller-principal",
            "reason": "caller tries to inject an approval receipt",
            "decision": "approved",
            "approval_receipt_id": caller_receipt.receipt_id,
            "source_system": caller_receipt.source_system,
            "principal_role": caller_receipt.principal_role,
            "receipt_hash": caller_receipt.receipt_hash,
        },
    )
    assert mutation.status_code == 422
    assert len(repository.list_approvals(scenario.scenario_id)) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scenario_id", "caller-scenario"),
        ("actor_id", "caller-principal"),
        ("policy_version", "caller-policy"),
    ],
)
def test_authority_attestation_cannot_be_replayed_across_approval_record_fields(
    field: str,
    value: str,
) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    expectation = ManagementApprovalExpectation(
        receipt_id=baseline.approval_receipt_id,
        scenario_id=baseline.scenario_id,
        baseline_id=baseline.baseline_id,
        baseline_name=baseline.baseline_name,
        scope=baseline.scope,
        release_id=baseline.release_id,
        policy_version=constraints.policy_version,
        actions_by_entity=baseline.actions_by_entity,
        source_snapshot_ids=baseline.source_snapshot_ids,
        baseline_content_hash=baseline.compute_canonical_hash(constraints=constraints),
        solver_problem_hash=compute_solver_problem_hash(options, constraints, 100_000.0),
    )
    verification = _approval_verifier(authority_receipt).verify(expectation)
    approval = ApprovalRecord(
        approval_id="authority-replay",
        scenario_id=authority_receipt.scenario_id,
        actor_id=authority_receipt.principal_id,
        decision="approved",
        reason="valid authority verification before record mutation",
        decided_at=MOMENT,
        policy_version=authority_receipt.policy_version,
        authority_receipt=authority_receipt,
        authority_verification=verification,
    )

    assert approval.authentic_approval_verified is True
    assert replace(approval, **{field: value}).authentic_approval_verified is False


@pytest.mark.parametrize(
    ("receipt_id", "expected_violation"),
    [
        ("ANY", "approval_receipt_id_invalid"),
        ("UNVERIFIED", "approval_receipt_id_invalid"),
        ("missing-receipt", "authoritative_approval_unresolved"),
    ],
)
def test_arbitrary_receipt_ids_fail_closed(
    receipt_id: str,
    expected_violation: str,
) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline(receipt_id=receipt_id)
    authority_receipt = _approval_receipt(baseline, options, constraints)
    verifier = _approval_verifier(authority_receipt)
    if receipt_id == "missing-receipt":
        verifier = FixedManagementApprovalReceiptVerifier(
            receipts={},
            source_system=APPROVAL_SOURCE,
            principal_id=APPROVAL_PRINCIPAL,
            principal_role=APPROVAL_ROLE,
            clock=lambda: MOMENT,
        )

    receipt = compare_solver_against_management_baseline(
        options_by_entity=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        approval_verifier=verifier,
    )

    assert receipt.superior_or_equal is False
    assert expected_violation in receipt.baseline_constraint_violations
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize("field", ["source_system", "principal_id", "principal_role"])
def test_authority_configuration_rejects_wildcards(field: str) -> None:
    values = {
        "source_system": APPROVAL_SOURCE,
        "principal_id": APPROVAL_PRINCIPAL,
        "principal_role": APPROVAL_ROLE,
    }
    values[field] = "ANY"

    with pytest.raises(ValueError, match="fixed non-wildcard"):
        FixedManagementApprovalReceiptVerifier(receipts={}, **values)


@pytest.mark.parametrize(
    ("changes", "expected_violation"),
    [
        ({"source_system": "caller-supplied-source"}, "approval_source_system_mismatch"),
        ({"principal_id": "Human/Ops:spoofed"}, "approval_principal_mismatch"),
        ({"principal_role": "untrusted-role"}, "approval_principal_role_mismatch"),
        ({"decision": "PENDING"}, "approval_decision_not_active"),
        ({"approval_reference_id": " "}, "approval_reference_missing"),
        ({"issued_at": ""}, "approval_issued_at_invalid"),
        ({"issued_at": "2026-06-01T00:00:00+08:00"}, "approval_issued_at_invalid"),
        ({"issued_at": "2026-07-01T00:00:00Z"}, "approval_issued_in_future"),
        ({"expires_at": "2026-06-28T08:59:59Z"}, "approval_expired"),
        ({"expires_at": "2026-05-01T00:00:00Z"}, "approval_time_window_invalid"),
        ({"expires_at": "2026-08-01T00:00:00+00:00"}, "approval_expires_at_invalid"),
        ({"scope": "tenant:other"}, "approval_scope_mismatch"),
        ({"release_id": "2026Q4"}, "approval_release_mismatch"),
        ({"policy_version": "caller-policy"}, "approval_policy_version_mismatch"),
        ({"baseline_content_hash": "0" * 64}, "approval_baseline_hash_mismatch"),
        ({"solver_problem_hash": "1" * 64}, "approval_solver_problem_hash_mismatch"),
        (
            {"actions_by_entity": {"store-001": NetworkAction.EXIT}},
            "approval_actions_domain_mismatch",
        ),
        (
            {"source_snapshot_ids": ("caller-snapshot",)},
            "approval_source_snapshots_mismatch",
        ),
        ({"receipt_hash": "2" * 64}, "approval_receipt_integrity_mismatch"),
    ],
)
def test_authoritative_receipt_mutations_fail_closed(
    changes: dict[str, object],
    expected_violation: str,
) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints, **changes)

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.superior_or_equal is False
    assert expected_violation in receipt.baseline_constraint_violations
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


def test_caller_baseline_mutation_cannot_redefine_expected_hashes() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    approved_baseline = _management_baseline()
    authority_receipt = _approval_receipt(approved_baseline, options, constraints)
    caller_mutation = replace(
        approved_baseline,
        actions_by_entity={
            **approved_baseline.actions_by_entity,
            "store-001": NetworkAction.EXIT,
        },
    )

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=caller_mutation,
        receipt=authority_receipt,
    )

    assert receipt.superior_or_equal is False
    assert {
        "approval_actions_domain_mismatch",
        "approval_baseline_hash_mismatch",
    } <= set(receipt.baseline_constraint_violations)
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize(
    ("mutation", "expected_violation"),
    [
        ("objective", "solve_objective_mismatch"),
        ("action", "selected_option_not_in_problem"),
        ("status", "solve_status_mismatch"),
        ("feasibility", "solve_feasibility_flag_mismatch"),
        ("counts", "solve_action_counts_mismatch"),
    ],
)
def test_forged_solve_result_mutations_fail_closed(
    mutation: str,
    expected_violation: str,
) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)

    if mutation == "objective":
        forged = replace(solve_result, objective_value=solve_result.objective_value + 1)
    elif mutation == "action":
        forged_action = replace(
            solve_result.selected_actions[0],
            expected_gross_margin=solve_result.selected_actions[0].expected_gross_margin + 1,
        )
        forged = replace(
            solve_result,
            selected_actions=(forged_action, *solve_result.selected_actions[1:]),
        )
    elif mutation == "status":
        forged = replace(solve_result, solver_status=STATUS_INFEASIBLE)
    elif mutation == "feasibility":
        forged = replace(solve_result, infeasible=True)
    else:
        forged = replace(solve_result, action_counts={NetworkAction.EXIT: 99})

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert receipt.superior_or_equal is False
    assert expected_violation in receipt.baseline_constraint_violations
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize(
    ("budget_cost", "risk_score"),
    [
        (100.00004, 0.22),
        (100.0, 0.22004),
    ],
)
def test_raw_hard_constraint_overflow_never_reaches_governed_enablement(
    budget_cost: float,
    risk_score: float,
) -> None:
    options = {
        "store-raw-boundary": (
            ActionOption(
                entity_id="store-raw-boundary",
                action=NetworkAction.KEEP,
                expected_gross_margin=100.0,
                budget_cost=budget_cost,
                risk_score=risk_score,
            ),
        )
    }
    constraints = NetPlanConstraints(max_budget=100.0, max_average_risk=0.22)
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline(
        actions_by_entity={"store-raw-boundary": NetworkAction.KEEP},
        source_snapshot_ids=(),
    )
    authority_receipt = _approval_receipt(baseline, options, constraints)

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=solve_result,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert solve_result.solver_status == STATUS_INFEASIBLE
    assert solve_result.selected_actions == ()
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize("target", ["primary", "alternative"])
def test_sub_tolerance_scalar_forgery_fails_exact_recomputation(target: str) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)

    if target == "primary":
        forged = replace(
            solve_result,
            objective_value=solve_result.objective_value + 5e-7,
        )
        expected_violation = "solve_objective_mismatch"
    else:
        forged_alternative = replace(
            solve_result.alternatives[0],
            objective_value=solve_result.alternatives[0].objective_value + 5e-7,
        )
        forged = replace(
            solve_result,
            alternatives=(forged_alternative, *solve_result.alternatives[1:]),
        )
        expected_violation = "alternative_metrics_mismatch"

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert expected_violation in receipt.baseline_constraint_violations
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize("public_path", ["solve", "problem_hash"])
def test_duplicate_entity_action_option_identity_is_rejected(public_path: str) -> None:
    options = {
        "store-duplicate": (
            ActionOption(
                entity_id="store-duplicate",
                action=NetworkAction.KEEP,
                expected_gross_margin=10.0,
                budget_cost=0.0,
                risk_score=0.0,
            ),
            ActionOption(
                entity_id="store-duplicate",
                action=NetworkAction.KEEP,
                expected_gross_margin=100.0,
                budget_cost=0.0,
                risk_score=0.0,
            ),
        )
    }
    constraints = NetPlanConstraints(max_budget=100.0)

    with pytest.raises(ValueError, match=r"duplicate \(entity_id, action\)"):
        if public_path == "solve":
            solve_network_plan(options_by_entity=options, constraints=constraints)
        else:
            compute_solver_problem_hash(options, constraints, 100_000.0)


def test_second_best_feasible_result_cannot_forge_solver_status_or_omit_alternatives() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    second_best = solve_result.alternatives[0]
    forged = replace(
        solve_result,
        solver_status=STATUS_FEASIBLE,
        objective_value=second_best.objective_value,
        selected_actions=second_best.actions,
        expected_gross_margin=second_best.expected_gross_margin,
        budget_usage=second_best.budget_usage,
        average_risk=second_best.average_risk,
        capacity_delta=second_best.capacity_delta,
        action_counts=second_best.action_counts,
        binding_constraints=second_best.binding_constraints,
        alternatives=(),
    )

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert {
        "solve_status_mismatch",
        "optimality_claim_mismatch",
        "alternative_count_mismatch",
    } <= set(receipt.baseline_constraint_violations)
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


@pytest.mark.parametrize("mutation", ["omission", "substitution"])
def test_alternative_set_mutations_fail_closed(mutation: str) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    assert len(solve_result.alternatives) >= 2

    if mutation == "omission":
        forged_alternatives = ()
        expected_violation = "alternative_count_mismatch"
    else:
        forged_alternatives = (
            solve_result.alternatives[1],
            solve_result.alternatives[0],
            *solve_result.alternatives[2:],
        )
        expected_violation = "alternative_content_mismatch"
    forged = replace(solve_result, alternatives=forged_alternatives)

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert expected_violation in receipt.baseline_constraint_violations
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


def test_authoritative_problem_hash_prevents_lowering_the_alternative_limit() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    forged = replace(solve_result, alternatives=())

    receipt = compare_solver_against_management_baseline(
        options_by_entity=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        alternative_limit=0,
        approval_verifier=_approval_verifier(authority_receipt),
    )

    assert "approval_solver_problem_hash_mismatch" in receipt.baseline_constraint_violations
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


def test_negative_alternative_limit_is_rejected() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints()

    with pytest.raises(ValueError, match="alternative_limit must be non-negative"):
        compute_solver_problem_hash(options, constraints, 100_000.0, -1)


@pytest.mark.parametrize("mutation", ["content", "multiplicity"])
def test_infeasibility_diagnosis_mutations_fail_closed(mutation: str) -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    constraints = _constraints(max_budget=100_000, min_expected_gross_margin=2_000_000)
    solve_result = solve_network_plan(options_by_entity=options, constraints=constraints)
    baseline = _management_baseline()
    authority_receipt = _approval_receipt(baseline, options, constraints)
    assert solve_result.infeasible is True
    assert solve_result.diagnostics

    if mutation == "content":
        forged_first = replace(
            solve_result.diagnostics[0],
            affected_stores=("forged-store",),
            required_relaxation="forged relaxation",
            business_impact="forged impact",
            suggested_action="forged action",
        )
        forged_diagnostics = (forged_first, *solve_result.diagnostics[1:])
    else:
        forged_diagnostics = (*solve_result.diagnostics, solve_result.diagnostics[-1])
    forged = replace(solve_result, diagnostics=forged_diagnostics)

    receipt = _compare(
        options=options,
        constraints=constraints,
        solve_result=forged,
        baseline=baseline,
        receipt=authority_receipt,
    )

    assert "infeasibility_diagnosis_mismatch" in receipt.baseline_constraint_violations
    assert receipt.business_uat_status == BUSINESS_UAT_UNVERIFIED
    assert receipt.governance_status == GOVERNED_DISABLED


def test_infeasible_max_average_risk_has_dedicated_diagnosis() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    result = solve_network_plan(
        options_by_entity=options,
        constraints=_constraints(max_average_risk=0.03),
    )

    assert result.solver_status == STATUS_INFEASIBLE
    assert result.infeasible is True
    viol_constraints = [d.violated_constraint for d in result.diagnostics]
    assert "max_average_risk" in viol_constraints


@pytest.mark.parametrize(
    ("option", "constraints", "expected_constraint"),
    (
        (
            ActionOption("store-precision", NetworkAction.KEEP, 10, 10.00004, 0.1),
            NetPlanConstraints(max_budget=10),
            "max_budget",
        ),
        (
            ActionOption("store-precision", NetworkAction.KEEP, 9.99996, 0, 0.1),
            NetPlanConstraints(max_budget=10, min_expected_gross_margin=10),
            "min_expected_gross_margin",
        ),
        (
            ActionOption("store-precision", NetworkAction.KEEP, 10, 0, 0.10004),
            NetPlanConstraints(max_budget=10, max_average_risk=0.1),
            "max_average_risk",
        ),
    ),
)
def test_sub_four_decimal_hard_constraint_violation_has_dedicated_diagnosis(
    option: ActionOption,
    constraints: NetPlanConstraints,
    expected_constraint: str,
) -> None:
    result = solve_network_plan(
        options_by_entity={option.entity_id: (option,)},
        constraints=constraints,
        isolate_process=False,
    )

    assert result.solver_status == STATUS_INFEASIBLE
    assert result.infeasible is True
    assert [item.violated_constraint for item in result.diagnostics] == [
        expected_constraint
    ]


def test_infeasible_max_action_counts_has_dedicated_diagnosis() -> None:
    store_move_only = ExistingStoreInput(
        store_id="store-forced-move",
        baseline_gross_margin=500_000,
        move_gross_margin_uplift=120_000,
        move_cost=260_000,
        move_risk=0.34,
    )
    forced_options = {
        "store-forced-move": (
            build_scenario_options(existing_stores=(store_move_only,))["store-forced-move"][2],  # MOVE option
        )
    }
    result = solve_network_plan(
        options_by_entity=forced_options,
        constraints=_constraints(max_action_counts={NetworkAction.MOVE: 0}),
    )

    assert result.solver_status == STATUS_INFEASIBLE
    assert result.infeasible is True
    viol_constraints = [d.violated_constraint for d in result.diagnostics]
    assert "max_action_counts.MOVE" in viol_constraints


def test_stale_solve_result_cannot_be_submitted_or_approved() -> None:
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="stale protection test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(max_budget=500_000),
        scenario_id="scenario-stale-test",
        correlation_id="corr-stale-test",
    )
    solve = service.solve(scenario.scenario_id)
    assert solve.is_stale(scenario) is False
    assert solve.problem_hash != ""

    # Update scenario parameters post-solve
    updated_scenario = service.update_scenario(
        scenario.scenario_id,
        constraints=_constraints(max_budget=300_000),
    )
    assert solve.is_stale(updated_scenario) is True

    # Submit for approval should fail due to stale solve result
    with pytest.raises(NetPlanApprovalError, match="stale solve result cannot be submitted"):
        service.submit_for_approval(scenario.scenario_id)

    # Force transition to PENDING_APPROVAL to test decide blocking as well
    repository.save_scenario(
        replace(updated_scenario, status=NetPlanScenarioStatus.PENDING_APPROVAL)
    )

    with pytest.raises(NetPlanApprovalError, match="stale solve result cannot be approved"):
        service.decide(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="attempt approval of stale solve",
            approval_receipt_id="dummy",
        )


def test_model_version_drift_makes_solve_stale_and_blocks_approval() -> None:
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="model version drift test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        scenario_id="scenario-model-version-drift",
        correlation_id="corr-model-version-drift",
    )
    solve = service.solve(scenario.scenario_id)
    assert solve.is_stale(scenario) is False
    assert solve.model_version == "netplan-network-baseline-v1"
    assert solve.to_dict()["model_version"] == "netplan-network-baseline-v1"

    # Simulate model_version drift (e.g. from v1 to v2)
    drifted_scenario = replace(scenario, model_version="netplan-network-baseline-v2")
    repository.save_scenario(drifted_scenario)

    assert solve.is_stale(drifted_scenario) is True

    # Submit for approval must be blocked due to stale result from model version drift
    with pytest.raises(NetPlanApprovalError, match="stale solve result cannot be submitted"):
        service.submit_for_approval(scenario.scenario_id)

    # Force status to PENDING_APPROVAL to test decide blocking as well
    repository.save_scenario(
        replace(drifted_scenario, status=NetPlanScenarioStatus.PENDING_APPROVAL)
    )

    with pytest.raises(NetPlanApprovalError, match="stale solve result cannot be approved"):
        service.decide(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="attempt approval of solve with drifted model version",
            approval_receipt_id="dummy",
        )


def test_all_structured_diagnostic_fields_rendered() -> None:
    options = build_scenario_options(existing_stores=_stores(), candidate_sites=_sites())
    result = solve_network_plan(
        options_by_entity=options,
        constraints=_constraints(max_budget=100_000, min_expected_gross_margin=2_000_000),
    )

    assert result.solver_status == STATUS_INFEASIBLE
    assert result.infeasible is True
    assert len(result.diagnostics) >= 1

    for diag in result.diagnostics:
        diag_dict = diag.to_dict()
        assert "violated_constraint" in diag_dict and diag_dict["violated_constraint"]
        assert "affected_stores" in diag_dict and isinstance(diag_dict["affected_stores"], (list, tuple))
        assert "required_relaxation" in diag_dict and diag_dict["required_relaxation"]
        assert "business_impact" in diag_dict and diag_dict["business_impact"]
        assert "suggested_action" in diag_dict and diag_dict["suggested_action"]


def test_update_scenario_lifecycle_restrictions() -> None:
    service = NetPlanService()
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="draft update test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        correlation_id="corr-draft-test",
    )
    # Updating draft succeeds
    updated = service.update_scenario(scenario.scenario_id, scenario_name="updated name")
    assert updated.scenario_name == "updated name"

    # Move to solved and submit for approval
    service.solve(scenario.scenario_id)
    service.submit_for_approval(scenario.scenario_id)

    # Updating pending_approval scenario fails
    with pytest.raises(ValueError, match="cannot update scenario"):
        service.update_scenario(scenario.scenario_id, scenario_name="invalid update")


def test_update_scenario_resets_solved_and_infeasible_to_draft_and_allows_resolving() -> None:
    service = NetPlanService()
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="re-solve test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        correlation_id="corr-resolve-test",
    )
    # Solve initial scenario -> status becomes SOLVED
    service.solve(scenario.scenario_id)
    s1 = service.repository.get_scenario(scenario.scenario_id)
    assert s1.status == NetPlanScenarioStatus.SOLVED

    # Updating parameters resets status to DRAFT
    updated = service.update_scenario(scenario.scenario_id, scenario_name="re-solve updated name")
    assert updated.status == NetPlanScenarioStatus.DRAFT

    # Re-solving updated scenario succeeds -> status becomes SOLVED again
    new_solve = service.solve(scenario.scenario_id)
    s2 = service.repository.get_scenario(scenario.scenario_id)
    assert s2.status == NetPlanScenarioStatus.SOLVED
    assert new_solve.result.solver_status == "optimal"


def test_partial_update_scenario_preserves_omitted_stores() -> None:
    service = NetPlanService()
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="partial update test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        correlation_id="corr-partial-test",
    )
    assert len(scenario.options_by_entity) == 4  # 2 stores + 2 candidates

    # Update candidate_sites only (existing_stores=None)
    updated = service.update_scenario(
        scenario.scenario_id,
        candidate_sites=[
            CandidateSiteInput(
                candidate_site_id="cand-new-99",
                expected_gross_margin=1_500_000,
                open_cost=500_000,
                risk_score=0.2,
            )
        ],
    )
    # Existing stores (store-001, store-002) must be preserved!
    assert "store-001" in updated.options_by_entity
    assert "store-002" in updated.options_by_entity
    assert "cand-new-99" in updated.options_by_entity


def test_netplan_api_runtime_error_does_not_leak_raw_message(monkeypatch) -> None:
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = service.create_scenario(
        tenant_id="tenant-1",
        scenario_name="runtime-err-test",
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=_constraints(),
        correlation_id="corr-netplan-err-test",
    )

    correlation_id = "corr-netplan-err-test"
    app = create_app(netplan_repository=repository)
    client = TestClient(
        app,
        headers={**auth_headers(Role.EXECUTIVE), "X-Correlation-ID": correlation_id},
    )

    def _broken_solve(self, *args, **kwargs):
        raise RuntimeError("secret_ortools_internal_pointer_0xdeadbeef_path=/root/secret")

    monkeypatch.setattr(NetPlanService, "solve", _broken_solve)

    response = client.post(
        f"/api/v1/netplan/scenarios/{scenario.scenario_id}/solve",
        json={"actor": "planner", "reason": "test solve error handling"},
    )

    assert response.status_code == 500
    assert "secret_ortools_internal_pointer" not in response.text
    assert correlation_id in response.text
    assert "NetPlan execution failed" in response.json()["detail"]


def test_multiperiod_problem_hash_and_result_validation() -> None:
    from solver.netplan import validate_network_plan_solve_result

    options = {
        "store-001": (
            ActionOption(
                entity_id="store-001",
                action=NetworkAction.KEEP,
                expected_gross_margin=100_000.0,
                budget_cost=0.0,
                risk_score=0.1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-1",),
            ),
            ActionOption(
                entity_id="store-001",
                action=NetworkAction.EXIT,
                expected_gross_margin=0.0,
                budget_cost=10_000.0,
                risk_score=0.05,
                capacity_delta=-1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-1",),
            ),
            ActionOption(
                entity_id="store-001",
                action=NetworkAction.KEEP,
                expected_gross_margin=200_000.0,
                budget_cost=0.0,
                risk_score=0.1,
                period_key="2027Q1",
                source_snapshot_ids=("snap-1",),
            ),
        ),
    }
    c1 = NetPlanConstraints(max_budget=50_000.0, enforce_multiperiod_sequencing=True)
    c2 = NetPlanConstraints(
        max_budget=50_000.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 50_000.0},
    )
    h1 = compute_solver_problem_hash(options, c1, 100_000.0, 1)
    h2 = compute_solver_problem_hash(options, c2, 100_000.0, 1)
    assert h1 != h2

    solved = solve_network_plan(
        options_by_entity=options,
        constraints=c1,
        alternative_limit=1,
        isolate_process=False,
    )
    assert solved.solver_status == STATUS_OPTIMAL
    assert validate_network_plan_solve_result(
        options_by_entity=options,
        constraints=c1,
        solve_result=solved,
        alternative_limit=1,
    ) == ()


PERIOD_CAPS = (
    "max_budget_by_period",
    "max_construction_days_by_period",
    "max_equipment_units_by_period",
    "max_labour_headcount_by_period",
)


def _as_persisted_without(obj, *fields: str):
    """``obj`` as a process that did not have ``fields`` yet pickled it.

    The keys are absent from the instance state, not blanked, so the document
    store writes the same bytes shape the earlier release wrote.
    """
    shadow = object.__new__(type(obj))
    shadow.__dict__.update({k: v for k, v in obj.__dict__.items() if k not in fields})
    return shadow


def _with_historical_constraints(scenario, *fields: str):
    return replace(
        scenario, constraints=_as_persisted_without(scenario.constraints, *fields)
    )


def _draft(scenario_id: str, constraints: NetPlanConstraints, *, tenant_id=NETPLAN_TENANT_ID):
    return NetPlanService(repository=InMemoryNetPlanRepository()).create_scenario(
        tenant_id=tenant_id,
        scenario_name=scenario_id,
        planning_horizon="2026Q3",
        existing_stores=_stores(),
        candidate_sites=_sites(),
        constraints=constraints,
        scenario_id=scenario_id,
        correlation_id=f"corr-{scenario_id}",
        created_at=MOMENT,
    )


def test_mixed_historical_and_current_scenarios_all_read_back_through_the_api(tmp_path) -> None:
    all_caps = {
        "max_budget_by_period": {"2026Q3": 400_000.0},
        "max_construction_days_by_period": {"2026Q3": 40.0},
        "max_equipment_units_by_period": {"2026Q3": 6.0},
        "max_labour_headcount_by_period": {"2026Q3": 8.0},
    }
    source = InMemoryNetPlanRepository()
    service = NetPlanService(repository=source)
    source.save_scenario(_draft("solved-before-caps", _constraints()))
    solve = service.solve("solved-before-caps")
    assert solve.result.alternatives

    # The same scenarios as current code writes them: the expected read-back.
    current = {
        "draft-before-caps": _draft("draft-before-caps", _constraints()),
        "solved-before-caps": source.get_scenario("solved-before-caps"),
        "partly-missing-caps": _draft(
            "partly-missing-caps",
            _constraints(max_budget_by_period=all_caps["max_budget_by_period"]),
        ),
        "current-single-period": _draft("current-single-period", _constraints()),
        "current-with-caps": _draft("current-with-caps", _constraints(**all_caps)),
    }
    path = str(tmp_path / "netplan.sqlite3")
    engine = SqliteEngine(path)
    writer = DurableNetPlanRepository(SqliteDocumentStore(engine))
    writer.save_scenario(
        _with_historical_constraints(
            current["draft-before-caps"], "enforce_multiperiod_sequencing", *PERIOD_CAPS
        )
    )
    writer.save_scenario(
        _with_historical_constraints(
            current["solved-before-caps"], "enforce_multiperiod_sequencing", *PERIOD_CAPS
        )
    )
    writer.save_scenario(
        _with_historical_constraints(current["partly-missing-caps"], *PERIOD_CAPS[1:])
    )
    writer.save_scenario(current["current-single-period"])
    writer.save_scenario(current["current-with-caps"])
    # The oldest solves also predate execution metadata and the constraint
    # classes on each alternative; the detail route serializes both.
    classes = ("modelled_constraint_classes", "unmodelled_constraint_classes")
    writer.save_solve(
        _as_persisted_without(
            replace(
                solve,
                result=replace(
                    solve.result,
                    alternatives=tuple(
                        _as_persisted_without(item, *classes, "is_multiperiod")
                        for item in solve.result.alternatives
                    ),
                ),
            ),
            "execution_metadata",
        )
    )
    engine.close()

    engine = SqliteEngine(path)
    try:
        repository = DurableNetPlanRepository(SqliteDocumentStore(engine))
        app = create_app(netplan_repository=repository)
        client = TestClient(app, headers=auth_headers(Role.EXECUTIVE))

        listed = client.get("/api/v1/netplan/scenarios")
        assert listed.status_code == 200, listed.text
        assert listed.json()["count"] == len(current)
        assert listed.json()["items"] == [item.to_dict() for item in current.values()]

        details = {}
        for scenario_id, expected in current.items():
            response = client.get(f"/api/v1/netplan/scenarios/{scenario_id}")
            assert response.status_code == 200, response.text
            details[scenario_id] = response.json()
            assert expected.to_dict().items() <= details[scenario_id].items()
        for name, caps in all_caps.items():
            assert details["current-with-caps"]["constraints"][name] == caps

        # Nothing is inferred for what the old solve never recorded: the solve
        # stays current, and an undeclared alternative still cannot be approved.
        restored = details["solved-before-caps"]["solve"]
        assert restored["execution_metadata"] == {}
        assert restored["problem_hash"] == solve.problem_hash
        assert restored["is_stale"] is False
        assert [item["modelled_constraint_classes"] for item in restored["result"]["alternatives"]] == (
            [[]] * len(solve.result.alternatives)
        )
        with pytest.raises(NetPlanApprovalError, match="declares neither modelled nor unmodelled"):
            NetPlanService(repository=repository)._require_disclosed_classes(
                repository.get_scenario("solved-before-caps"),
                repository.get_solve("solved-before-caps"),
                selected_candidate_id="solved-before-caps:alternative:1",
            )

        assert client.get("/api/v1/netplan/scenarios/unknown").status_code == 404
        anonymous = TestClient(app)
        assert anonymous.get("/api/v1/netplan/scenarios").status_code in {401, 403}
        assert (
            anonymous.get("/api/v1/netplan/scenarios/draft-before-caps").status_code
            in {401, 403}
        )
    finally:
        engine.close()


def test_historical_scenarios_stay_inside_their_tenant_and_object_scope(native_owner) -> None:  # noqa: F811
    def owned(scenario_id: str, tenant_id: str):
        scenario = _draft(scenario_id, _constraints(), tenant_id=tenant_id)
        return replace(
            scenario,
            options_by_entity={
                OWNED_STORE: tuple(
                    replace(option, entity_id=OWNED_STORE)
                    for option in scenario.options_by_entity["store-001"]
                )
            },
        )

    current = owned("owner-current", OWNER_TENANT)
    historical = owned("owner-historical", OWNER_TENANT)
    foreign = owned("foreign-historical", "foreign-tenant")
    native_owner.netplan(OWNER_TENANT).save_scenario(
        _with_historical_constraints(historical, *PERIOD_CAPS)
    )
    native_owner.netplan(OWNER_TENANT).save_scenario(current)
    native_owner.netplan("foreign-tenant").save_scenario(
        _with_historical_constraints(foreign, *PERIOD_CAPS)
    )

    path = "/api/v1/netplan/scenarios"
    get = native_owner.client.get
    listed = get(path, headers=owner_headers())
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"items": [historical.to_dict(), current.to_dict()], "count": 2}
    for scenario in (historical, current):
        detail = get(f"{path}/{scenario.scenario_id}", headers=owner_headers())
        assert detail.status_code == 200, detail.text
        assert scenario.to_dict().items() <= detail.json().items()

    assert get(f"{path}/foreign-historical", headers=owner_headers()).status_code == 404
    assert get(f"{path}/unknown", headers=owner_headers()).status_code == 404
    for actor, status in (("foreign", 404), ("outside", 404), ("viewer", 403)):
        refused = get(f"{path}/owner-historical", headers=owner_headers(actor))
        assert refused.status_code == status, refused.text
    assert get(path, headers=owner_headers("outside")).json() == {"items": [], "count": 0}
    assert get(path, headers=owner_headers("viewer")).status_code == 403
    assert get(path).status_code == 401


# problem_hash values recorded by release 584986037 (before the period caps and
# the identity rules) when its own service created and solved these inputs.
_RECORDED_SOLVES = {
    "old-plain": (
        (OWNED_STORE,), (),
        "b1798356219164a6771ddaef5eb7224833ae3dee7b51a375acac872c756fb9d4",
    ),
    "old-padded-store": (
        (f" {OWNED_STORE} ",), (),
        "4d6f2b6fe9b876e0e42d60d3adb0e86b556840671cd6fe406e0a75fa72d2defe",
    ),
    "old-padded-site": (
        (OWNED_STORE,), (" site-9 ",),
        "45cfbc310feeff917e7117d30ed227b011fd5b1e2c26b02e675edb631e2a714f",
    ),
    "old-distinct-ids": (
        (OWNED_STORE, f"{OWNED_STORE} "), (),
        "0a64a2d4510e929bb7f0149351e577d9981a4fb89054107f5326bca54b2ad90b",
    ),
}


def _recorded_solve(scenario_id: str):
    """The scenario and solve 584986037 stored, ids exactly as it keyed them.

    Current code refuses to build padded ids, so solve under clean stand-ins and
    put the recorded ids back. The digest proves the domain is the original one:
    it is that release's formula over the restored options.
    """
    stores, sites, recorded_hash = _RECORDED_SOLVES[scenario_id]
    stand_ins = {f"entity-{index}": raw for index, raw in enumerate((*stores, *sites))}
    clean = list(stand_ins)
    source = InMemoryNetPlanRepository()
    service = NetPlanService(repository=source)
    service.create_scenario(
        tenant_id=OWNER_TENANT,
        scenario_name=scenario_id,
        planning_horizon="2026Q4",
        existing_stores=[
            {
                "store_id": entity,
                "baseline_gross_margin": 180_000,
                "improve_gross_margin_uplift": 90_000,
                "improve_cost": 80_000,
                "move_gross_margin_uplift": 130_000,
                "move_cost": 140_000,
                "exit_cost": 20_000,
                "source_snapshot_ids": ["snap-1"],
            }
            for entity in clean[: len(stores)]
        ],
        candidate_sites=[
            {
                "candidate_site_id": entity,
                "expected_gross_margin": 160_000,
                "open_cost": 120_000,
                "risk_score": 0.2,
                "source_snapshot_ids": ["snap-2"],
            }
            for entity in clean[len(stores) :]
        ],
        constraints=NetPlanConstraints(max_budget=300_000, max_average_risk=0.6),
        scenario_id=scenario_id,
        correlation_id=f"corr-{scenario_id}",
        created_at=MOMENT,
    )
    solve = service.solve(scenario_id, solved_at=MOMENT)

    def original(options):
        return tuple(replace(o, entity_id=stand_ins[o.entity_id]) for o in options)

    scenario = source.get_scenario(scenario_id)
    scenario = _with_historical_constraints(
        replace(
            scenario,
            options_by_entity={
                stand_ins[entity]: original(options)
                for entity, options in scenario.options_by_entity.items()
            },
        ),
        "enforce_multiperiod_sequencing",
        *PERIOD_CAPS,
    )
    solve = replace(
        solve,
        problem_hash=recorded_hash,
        result=replace(
            solve.result,
            selected_actions=original(solve.result.selected_actions),
            alternatives=tuple(
                replace(item, actions=original(item.actions))
                for item in solve.result.alternatives
            ),
        ),
    )
    return scenario, solve


def _hash_as_584986037(scenario) -> str:
    return canonical_sha256(
        {
            "entities": sorted(scenario.options_by_entity),
            "options": {
                entity: [option.to_dict() for option in options]
                for entity, options in scenario.options_by_entity.items()
            },
            "constraints": scenario.constraints.to_dict(),
            "risk_penalty": 100_000.0,
            "alternative_limit": 3,
            "model_version": scenario.model_version,
        }
    )


def _register_recorded_ids(owner) -> None:
    padded = f" {OWNED_STORE} "
    trailing = f"{OWNED_STORE} "
    registered = owner.stores.get_store(OWNED_STORE)
    for store_id in (padded, trailing):
        owner.stores.save_store(replace(registered, store_id=store_id))
    # Explicit store grants are trimmed, so only a tenant-wide actor reaches a
    # store registered under a padded id.
    owner.mappings["creator"]["scope"]["store_ids"] = []
    listing = {
        "id": "listing-9",
        "tenantId": OWNER_TENANT,
        "storeId": OWNED_STORE,
        "regionId": "north",
    }
    site = {"id": " site-9 ", "listingId": "listing-9", "tenantId": OWNER_TENANT}
    owner.listing_state.save(
        OWNER_TENANT, {"listings": [listing], "candidates": [site]}
    )


def test_solved_history_with_ids_current_rules_refuse_reads_back_as_stale(native_owner) -> None:  # noqa: F811
    _register_recorded_ids(native_owner)
    repository = native_owner.netplan(OWNER_TENANT)
    solves = {}
    for scenario_id in _RECORDED_SOLVES:
        scenario, solves[scenario_id] = _recorded_solve(scenario_id)
        repository.save_scenario(scenario)
        repository.save_solve(solves[scenario_id])
    current = _draft("current", _constraints(), tenant_id=OWNER_TENANT)
    current = replace(
        current,
        options_by_entity={
            OWNED_STORE: tuple(
                replace(option, entity_id=OWNED_STORE)
                for option in current.options_by_entity["store-001"]
            )
        },
    )
    repository.save_scenario(current)
    NetPlanService(repository=repository).solve("current")

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    listed = client.get(path, headers=owner_headers())
    assert listed.status_code == 200, listed.text
    listed_items = {item["scenario_id"]: item for item in listed.json()["items"]}
    assert list(listed_items) == [*_RECORDED_SOLVES, "current"]
    assert listed.json()["count"] == len(listed_items)

    for scenario_id, (stores, sites, recorded_hash) in _RECORDED_SOLVES.items():
        restored = repository.get_scenario(scenario_id)
        assert _hash_as_584986037(restored) == recorded_hash
        response = client.get(f"{path}/{scenario_id}", headers=owner_headers())
        assert response.status_code == 200, response.text
        detail = response.json()
        assert listed_items[scenario_id].items() <= detail.items()
        # Every id comes back as stored: not trimmed, merged or dropped.
        assert set(detail["options_by_entity"]) == {*stores, *sites}
        for entity, options in detail["options_by_entity"].items():
            assert {option["entity_id"] for option in options} == {entity}
        assert detail["solve"]["result"] == solves[scenario_id].result.to_dict()
        assert detail["solve"]["problem_hash"] == recorded_hash
        # Only the solve whose ids are still accepted stays current.
        incompatible = scenario_id != "old-plain"
        assert detail["solve"]["is_stale"] is incompatible
        readiness = detail["approval_disclosure_readiness"]
        assert readiness["ready"] is False
        assert (readiness["blocker"] == "missing_or_stale_solve") is incompatible

    detail = client.get(f"{path}/current", headers=owner_headers())
    assert detail.status_code == 200, detail.text
    assert detail.json()["solve"]["is_stale"] is False

    # Readable is not usable: nothing downstream accepts the incompatible solve.
    for scenario_id in ("old-padded-store", "old-padded-site", "old-distinct-ids"):
        before = repository.get_scenario(scenario_id)
        submitted = client.post(
            f"{path}/{scenario_id}/submit",
            headers=owner_headers(key=f"submit-{scenario_id}"),
            json={"reason": "submit old solve"},
        )
        assert submitted.status_code == 422, submitted.text
        assert "stale solve result" in submitted.json()["detail"]
        resolved = client.post(
            f"{path}/{scenario_id}/solve",
            headers=owner_headers(key=f"solve-{scenario_id}"),
            json={"reason": "solve old scenario"},
        )
        assert resolved.status_code == 422, resolved.text
        assert "cannot have leading or trailing whitespace" in resolved.json()["detail"]
        assert repository.get_scenario(scenario_id) == before
        assert repository.get_solve(scenario_id) == solves[scenario_id]

        repository.save_scenario(replace(before, status=NetPlanScenarioStatus.PENDING_APPROVAL))
        with pytest.raises(NetPlanApprovalError, match="stale solve result cannot be approved"):
            NetPlanService(repository=repository).decide(
                scenario_id, actor_id="creator", reason="approve old solve"
            )
        repository.save_scenario(before)

    for actor, status in (("foreign", 404), ("outside", 404), ("viewer", 403)):
        for scenario_id in ("old-padded-store", "old-padded-site"):
            refused = client.get(f"{path}/{scenario_id}", headers=owner_headers(actor))
            assert refused.status_code == status, refused.text
    # A grant for the clean id is not a grant for the padded ones.
    scoped = client.get(path, headers=owner_headers("finance"))
    assert [item["scenario_id"] for item in scoped.json()["items"]] == [
        "old-plain",
        "old-padded-site",
        "current",
    ]
    for scenario_id in ("old-padded-store", "old-distinct-ids"):
        hidden = client.get(f"{path}/{scenario_id}", headers=owner_headers("finance"))
        assert hidden.status_code == 404, hidden.text
    assert client.get(f"{path}/unknown", headers=owner_headers()).status_code == 404


_SOLVE_STATES = (
    ("none", None),
    ("empty-hash", {"problem_hash": ""}),
    ("other-version", {"model_version": "netplan-network-baseline-v0"}),
    ("matched", {}),
)


def _save_for_solve_state(repository, scenario, solve, scenario_id: str, solve_overrides):
    repository.save_scenario(replace(scenario, scenario_id=scenario_id))
    if solve_overrides is not None:
        repository.save_solve(replace(solve, scenario_id=scenario_id, **solve_overrides))


def _assert_value_error(fn, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        fn()


def test_corrupt_solved_history_is_refused_even_when_its_ids_are_also_old(native_owner) -> None:  # noqa: F811
    _register_recorded_ids(native_owner)
    repository = native_owner.netplan(OWNER_TENANT)

    def stray(entity, options):
        # The trimmed twin of a padded key, or another store altogether.
        inner = entity.strip() if entity != entity.strip() else "store-elsewhere"
        return (replace(options[0], entity_id=inner), *options[1:])

    def repeated(entity, options):
        return (*options, options[0])

    corrupt = {}
    for source_id in ("old-padded-store", "old-padded-site", "old-distinct-ids"):
        scenario, solve = _recorded_solve(source_id)
        repository.save_scenario(scenario)
        repository.save_solve(solve)
        for index, entity in enumerate(scenario.options_by_entity):
            for defect, message in ((stray, "does not match domain"), (repeated, "duplicate")):
                domain = {
                    **scenario.options_by_entity,
                    entity: defect(entity, scenario.options_by_entity[entity]),
                }
                for order in (1, -1):
                    ordered_domain = {
                        key: domain[key][::order] for key in list(domain)[::order]
                    }
                    for state_name, solve_overrides in _SOLVE_STATES:
                        scenario_id = f"{source_id}-{index}-{defect.__name__}-{order}-{state_name}"
                        corrupt[scenario_id] = (message, solve_overrides is not None)
                        _save_for_solve_state(
                            repository,
                            replace(scenario, options_by_entity=ordered_domain),
                            solve,
                            scenario_id,
                            solve_overrides,
                        )
    # So is a row that declares a period for only some of its options.
    base_scenario, base_solve = _recorded_solve("old-padded-store")
    padded_key = next(iter(base_scenario.options_by_entity))
    kept = base_scenario.options_by_entity[padded_key][0]
    mixed_periods = (replace(kept, period_key="2026Q4"), replace(kept, period_key=""))
    for order in (1, -1):
        for state_name, solve_overrides in _SOLVE_STATES:
            scenario_id = f"old-padded-store-mixed-periods-{order}-{state_name}"
            corrupt[scenario_id] = ("mixed blank", solve_overrides is not None)
            _save_for_solve_state(
                repository,
                replace(
                    base_scenario,
                    options_by_entity={padded_key: mixed_periods[::order]},
                ),
                base_solve,
                scenario_id,
                solve_overrides,
            )
    assert len(corrupt) == 22 * len(_SOLVE_STATES)

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    # Neither list nor detail may expose corrupt rows, regardless of solve state.
    listed = client.get(path, headers=owner_headers())
    assert listed.status_code == 500, (listed.status_code, listed.text)

    for scenario_id, (message, has_solve) in corrupt.items():
        stored = repository.get_scenario(scenario_id)
        _assert_value_error(stored.to_dict, message)
        if has_solve:
            _assert_value_error(
                lambda s=stored, sid=scenario_id: repository.get_solve(sid).is_stale(s),
                message,
            )
        detail = client.get(f"{path}/{scenario_id}", headers=owner_headers())
        assert detail.status_code == 500, (scenario_id, detail.status_code, detail.text)
        for actor, expected_status in (("foreign", 404), ("outside", 404), ("viewer", 403)):
            refused_auth = client.get(f"{path}/{scenario_id}", headers=owner_headers(actor))
            assert refused_auth.status_code == expected_status, (scenario_id, actor, refused_auth.text)

    # Downstream mutations and approvals stay refused on corrupt rows.
    sample_id = "old-padded-store-0-stray-1-matched"
    sample_stored = repository.get_scenario(sample_id)
    for action in ("submit", "solve"):
        refused = client.post(
            f"{path}/{sample_id}/{action}",
            headers=owner_headers(key=f"{action}-{sample_id}"),
            json={"reason": f"{action} corrupt history"},
        )
        assert refused.status_code == 422, refused.text
        assert "does not match domain" in refused.json()["detail"]
    assert repository.get_scenario(sample_id) == sample_stored
    repository.save_scenario(
        replace(sample_stored, status=NetPlanScenarioStatus.PENDING_APPROVAL)
    )
    _assert_value_error(
        lambda: NetPlanService(repository=repository).decide(
            sample_id, actor_id="creator", reason="approve corrupt history"
        ),
        "does not match domain",
    )
    repository.save_scenario(sample_stored)

    # The rows they were derived from are old, not corrupt, and stay readable.
    for scenario_id in ("old-padded-store", "old-padded-site", "old-distinct-ids"):
        detail = client.get(f"{path}/{scenario_id}", headers=owner_headers())
        assert detail.status_code == 200, detail.text
        assert detail.json()["solve"]["is_stale"] is True


def test_restricted_operator_corrupt_list_and_detail_vs_out_of_scope_corrupt(native_owner) -> None:  # noqa: F811
    _register_recorded_ids(native_owner)
    repository = native_owner.netplan(OWNER_TENANT)
    plain_scenario, plain_solve = _recorded_solve("old-plain")
    padded_scenario, padded_solve = _recorded_solve("old-padded-store")

    # Valid mixed set for finance (no solve, empty hash, other version, matched,
    # plus a valid multiperiod scenario repeating KEEP across disjoint periods).
    valid_ids = []
    for state_name, solve_overrides in _SOLVE_STATES:
        scenario_id = f"valid-plain-{state_name}"
        valid_ids.append(scenario_id)
        _save_for_solve_state(repository, plain_scenario, plain_solve, scenario_id, solve_overrides)
    plain_keep = plain_scenario.options_by_entity[OWNED_STORE][0]
    multiperiod_scenario = replace(
        plain_scenario,
        options_by_entity={
            OWNED_STORE: (
                replace(plain_keep, period_key="2026Q4"),
                replace(plain_keep, period_key="2027Q1"),
            )
        },
    )
    valid_ids.append("valid-multiperiod-repeated-action")
    _save_for_solve_state(
        repository,
        multiperiod_scenario,
        plain_solve,
        "valid-multiperiod-repeated-action",
        {"problem_hash": ""},
    )

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    valid_listed = client.get(path, headers=owner_headers("finance"))
    assert valid_listed.status_code == 200, valid_listed.text
    assert [item["scenario_id"] for item in valid_listed.json()["items"]] == valid_ids
    for scenario_id in valid_ids:
        detail = client.get(f"{path}/{scenario_id}", headers=owner_headers("finance"))
        assert detail.status_code == 200, (scenario_id, detail.text)
        assert list(detail.json()["options_by_entity"]) == [OWNED_STORE]

    # Out-of-scope corrupt row: finance's scope excludes padded outer key, so
    # finance still lists only its valid rows and gets 404 on detail; creator gets 500.
    padded_key = next(iter(padded_scenario.options_by_entity))
    out_of_scope_corrupt = replace(
        padded_scenario,
        options_by_entity={
            padded_key: (
                replace(padded_scenario.options_by_entity[padded_key][0], entity_id=OWNED_STORE),
                *padded_scenario.options_by_entity[padded_key][1:],
            )
        },
    )
    _save_for_solve_state(
        repository, out_of_scope_corrupt, padded_solve, "out-of-scope-corrupt", None
    )
    finance_listed = client.get(path, headers=owner_headers("finance"))
    assert finance_listed.status_code == 200, finance_listed.text
    assert [item["scenario_id"] for item in finance_listed.json()["items"]] == valid_ids
    assert (
        client.get(f"{path}/out-of-scope-corrupt", headers=owner_headers("finance")).status_code
        == 404
    )
    assert client.get(path, headers=owner_headers("creator")).status_code == 500
    assert (
        client.get(f"{path}/out-of-scope-corrupt", headers=owner_headers("creator")).status_code
        == 500
    )

    # Outer-authorized, inner-corrupt rows: outer key is OWNED_STORE (authorized
    # for finance), inner option is mismatched or duplicate across all solve states.
    plain_options = plain_scenario.options_by_entity[OWNED_STORE]
    in_scope_defects = {
        "inner-other": (
            (replace(plain_options[0], entity_id="store-elsewhere"), *plain_options[1:]),
            "does not match domain",
        ),
        "inner-padded": (
            (replace(plain_options[0], entity_id=f" {OWNED_STORE} "), *plain_options[1:]),
            "does not match domain",
        ),
        "inner-duplicate": (
            (*plain_options, plain_options[0]),
            "duplicate",
        ),
    }
    in_scope_ids = {}
    for defect_name, (bad_options, message) in in_scope_defects.items():
        for order in (1, -1):
            for state_name, solve_overrides in _SOLVE_STATES:
                scenario_id = f"finance-{defect_name}-{order}-{state_name}"
                in_scope_ids[scenario_id] = (message, solve_overrides is not None)
                _save_for_solve_state(
                    repository,
                    replace(plain_scenario, options_by_entity={OWNED_STORE: bad_options[::order]}),
                    plain_solve,
                    scenario_id,
                    solve_overrides,
                )

    assert client.get(path, headers=owner_headers("finance")).status_code == 500
    for scenario_id, (message, has_solve) in in_scope_ids.items():
        stored = repository.get_scenario(scenario_id)
        _assert_value_error(stored.to_dict, message)
        if has_solve:
            _assert_value_error(
                lambda s=stored, sid=scenario_id: repository.get_solve(sid).is_stale(s),
                message,
            )
        detail = client.get(f"{path}/{scenario_id}", headers=owner_headers("finance"))
        assert detail.status_code == 500, (scenario_id, detail.status_code, detail.text)
        for actor, expected_status in (("foreign", 404), ("outside", 404), ("viewer", 403)):
            assert (
                client.get(f"{path}/{scenario_id}", headers=owner_headers(actor)).status_code
                == expected_status
            )


def _store_in_period(
    store_id: str, period_key: str, destination: str | None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "store_id": store_id,
        "period_key": period_key,
        "baseline_gross_margin": 100.0,
        "improve_gross_margin_uplift": 10.0,
        "improve_cost": 10.0,
        "move_gross_margin_uplift": 1_000.0,
        "move_cost": 20.0,
        "exit_cost": 0.0,
        "source_snapshot_ids": [f"snap-{period_key}"],
    }
    if destination is not None:
        payload["move_destination_site_id"] = destination
    return payload


def _assert_submit_changes_nothing(owner, scenario_id: str, message: str) -> None:
    """Submit is refused before the save and before any accepted audit event."""
    repository = owner.netplan(OWNER_TENANT)
    before = repository.get_scenario(scenario_id)
    solve = repository.get_solve(scenario_id)
    audited = {event.event_id for event in owner.audit.list_events()}
    refused = owner.client.post(
        f"/api/v1/netplan/scenarios/{scenario_id}/submit",
        headers=owner_headers(key=f"submit-{scenario_id}"),
        json={"reason": "submit refused scenario"},
    )
    assert refused.status_code == 422, refused.text
    assert message in refused.json()["detail"]
    with pytest.raises(NetPlanApprovalError, match=message):
        NetPlanService(repository=repository).submit_for_approval(scenario_id)
    assert repository.get_scenario(scenario_id) == before
    assert repository.get_solve(scenario_id) == solve
    assert not any(
        event.event_type == "netplan.submitted.v1" or event.outcome == "accepted"
        for event in owner.audit.list_events()
        if event.event_id not in audited
    )


@pytest.mark.parametrize("p2_dest", ["C -> D", "site-c", None])
def test_multiperiod_move_draft_without_leases_reads_back_but_is_not_solved(
    native_owner,  # noqa: F811
    p2_dest: str | None,
) -> None:
    _register_recorded_ids(native_owner)
    repository = native_owner.netplan(OWNER_TENANT)
    historical, solve = _recorded_solve("old-padded-store")
    repository.save_scenario(historical)
    repository.save_solve(solve)

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    p1_dest = f"{OWNED_STORE} -> B"

    created = client.post(
        path,
        headers=owner_headers(key="create-move-draft"),
        json={
            "tenant_id": OWNER_TENANT,
            "scenario_name": "move-draft",
            "scenario_id": "move-draft",
            "planning_horizon": "2026-10-01..2027-03-31",
            "constraints": {"max_budget": 500_000.0, "enforce_lease_admissibility": True},
            "existing_stores": [
                _store_in_period(OWNED_STORE, "2026Q4", p1_dest),
                _store_in_period(OWNED_STORE, "2027Q1", p2_dest),
            ],
        },
    )
    assert created.status_code == 201, created.text
    label = p2_dest or "unassigned-destination"
    moves = [
        option["lease_admissibility"]
        for option in created.json()["options_by_entity"][OWNED_STORE]
        if option["period_key"] == "2027Q1" and option["action"] == "MOVE"
    ]
    # Both possible origins keep their own full id.
    assert [move["entity_id"] for move in moves] == [
        f"{OWNED_STORE} -> {label}",
        f"{p1_dest} -> {label}",
    ]
    assert {move["status"] for move in moves} == {"UNMEASURED"}

    def assert_reads_back() -> None:
        listed = client.get(path, headers=owner_headers())
        assert listed.status_code == 200, listed.text
        items = {item["scenario_id"]: item for item in listed.json()["items"]}
        assert list(items) == ["old-padded-store", "move-draft"]
        detail = client.get(f"{path}/move-draft", headers=owner_headers())
        assert detail.status_code == 200, detail.text
        assert (
            created.json()["options_by_entity"]
            == items["move-draft"]["options_by_entity"]
            == detail.json()["options_by_entity"]
        )

    assert_reads_back()
    for actor, status in (("foreign", 404), ("outside", 404), ("viewer", 403)):
        refused = client.get(f"{path}/move-draft", headers=owner_headers(actor))
        assert refused.status_code == status, refused.text

    # Both origins parse to one source for the solver, which refuses the domain.
    before = repository.get_scenario("move-draft")
    solved = client.post(
        f"{path}/move-draft/solve",
        headers=owner_headers(key="solve-move-draft"),
        json={"reason": "solve draft without leases"},
    )
    assert solved.status_code == 422, solved.text
    assert "duplicate" in solved.json()["detail"]
    assert repository.get_scenario("move-draft") == before
    assert repository.get_solve("move-draft") is None
    repository.save_scenario(replace(before, status=NetPlanScenarioStatus.SOLVED))
    _assert_submit_changes_nothing(native_owner, "move-draft", "duplicate")
    assert_reads_back()


def test_move_draft_whose_origins_print_the_same_lease_id_reads_back(native_owner) -> None:  # noqa: F811
    # The two origins differ only by a space before the arrow. Without evidence
    # the builder records both moves to C under one lease id.
    entity, other = f"{OWNED_STORE} -> B", f"{OWNED_STORE}  -> B"
    registered = native_owner.stores.get_store(OWNED_STORE)
    for store_id in (entity, other):
        native_owner.stores.save_store(replace(registered, store_id=store_id))
    native_owner.mappings["creator"]["scope"]["store_ids"] = []
    repository = native_owner.netplan(OWNER_TENANT)

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    created = client.post(
        path,
        headers=owner_headers(key="create-same-id"),
        json={
            "tenant_id": OWNER_TENANT,
            "scenario_name": "same-id",
            "scenario_id": "same-id",
            "planning_horizon": "2026-10-01..2027-03-31",
            "constraints": {"max_budget": 500_000.0, "enforce_lease_admissibility": True},
            "existing_stores": [
                _store_in_period(entity, "2026Q4", other),
                _store_in_period(entity, "2027Q1", "C"),
            ],
        },
    )
    assert created.status_code == 201, created.text
    options = created.json()["options_by_entity"]
    moves = [
        option["lease_admissibility"]
        for option in options[entity]
        if option["period_key"] == "2027Q1" and option["action"] == "MOVE"
    ]
    assert [move["entity_id"] for move in moves] == [f"{entity} -> C"] * 2
    assert {move["status"] for move in moves} == {"UNMEASURED"}

    def read_back() -> dict[str, object]:
        listed = client.get(path, headers=owner_headers())
        assert listed.status_code == 200, listed.text
        (item,) = listed.json()["items"]
        detail = client.get(f"{path}/same-id", headers=owner_headers())
        assert detail.status_code == 200, detail.text
        assert item["options_by_entity"] == detail.json()["options_by_entity"] == options
        return detail.json()

    assert read_back()["solve"] is None
    draft = repository.get_scenario("same-id")
    _, old_solve = _recorded_solve("old-plain")

    def assert_not_solved() -> None:
        before = repository.get_scenario("same-id")
        recorded = repository.get_solve("same-id")
        solved = client.post(
            f"{path}/same-id/solve",
            headers=owner_headers(key=f"solve-{before.status.value}-{recorded is None}"),
            json={"reason": "solve draft without leases"},
        )
        assert solved.status_code == 422, solved.text
        assert "duplicate" in solved.json()["detail"]
        assert repository.get_scenario("same-id") == before
        assert repository.get_solve("same-id") == recorded

    assert_not_solved()
    with pytest.raises(ValueError, match="duplicate"):
        validate_network_plan_solve_result(
            options_by_entity=draft.options_by_entity,
            constraints=draft.constraints,
            solve_result=old_solve.result,
        )

    repository.save_scenario(replace(draft, status=NetPlanScenarioStatus.SOLVED))
    _assert_submit_changes_nothing(native_owner, "same-id", "duplicate")

    # An old solve left on the scenario is shown, marked stale, and unusable.
    repository.save_solve(replace(old_solve, scenario_id="same-id"))
    detail = read_back()
    assert detail["solve"]["is_stale"] is True
    assert detail["approval_disclosure_readiness"]["blocker"] == "missing_or_stale_solve"
    assert_not_solved()
    _assert_submit_changes_nothing(native_owner, "same-id", "stale solve result")


# Two stored options sharing an entity, a period and an action. ``leases`` is
# what each recorded: a lease id, optionally "?" when it is UNMEASURED, or None.
# Expected columns: list and detail return it / the solver accepts the domain /
# submit accepts it. DEFER is a candidate site's KEEP.
_NO, _YES = False, True
_DUPLICATE_OPTIONS = [
    # period blank: one action per entity, whatever the lease ids say
    ("", "KEEP", ("A", "A"), _NO, _NO, _NO),
    ("", "KEEP", ("A", "B"), _NO, _YES, _NO),
    ("", "KEEP", ("A", None), _NO, _NO, _NO),
    ("", "KEEP", (None, None), _NO, _NO, _NO),
    ("", "IMPROVE", ("A", "A"), _NO, _NO, _NO),
    ("", "IMPROVE", ("A", "B"), _NO, _YES, _NO),
    ("", "IMPROVE", ("A", None), _NO, _NO, _NO),
    ("", "IMPROVE", (None, None), _NO, _NO, _NO),
    ("", "MOVE", ("A -> C", "A -> C"), _NO, _NO, _NO),
    ("", "MOVE", ("A -> C?", "A -> C?"), _NO, _NO, _NO),
    ("", "MOVE", ("A -> C", "B -> C"), _NO, _YES, _NO),
    ("", "MOVE", ("A -> C", None), _NO, _NO, _NO),
    ("", "MOVE", (None, None), _NO, _NO, _NO),
    ("", "EXIT", ("A", "A"), _NO, _NO, _NO),
    ("", "EXIT", ("A", "B"), _NO, _YES, _NO),
    ("", "EXIT", ("A", None), _NO, _NO, _NO),
    ("", "EXIT", (None, None), _NO, _NO, _NO),
    ("", "OPEN", ("A", "A"), _NO, _NO, _NO),
    ("", "OPEN", ("A", "B"), _NO, _NO, _NO),
    ("", "OPEN", ("A", None), _NO, _NO, _NO),
    ("", "OPEN", (None, None), _NO, _NO, _NO),
    ("", "DEFER", ("A", "A"), _NO, _NO, _NO),
    ("", "DEFER", ("A", "B"), _NO, _NO, _NO),
    ("", "DEFER", ("A", None), _NO, _NO, _NO),
    ("", "DEFER", (None, None), _NO, _NO, _NO),
    # period declared: only actions leaving a site can differ by origin
    ("2026Q4", "KEEP", ("A", "A"), _NO, _NO, _NO),
    ("2026Q4", "KEEP", ("A?", "A?"), _NO, _NO, _NO),
    ("2026Q4", "KEEP", ("A", "B"), _YES, _YES, _YES),
    ("2026Q4", "KEEP", ("A", "A "), _YES, _NO, _NO),
    ("2026Q4", "KEEP", ("A", None), _NO, _NO, _NO),
    ("2026Q4", "KEEP", (None, None), _NO, _NO, _NO),
    ("2026Q4", "IMPROVE", ("A", "A"), _NO, _NO, _NO),
    ("2026Q4", "IMPROVE", ("A?", "A?"), _NO, _NO, _NO),
    ("2026Q4", "IMPROVE", ("A", "B"), _YES, _YES, _YES),
    ("2026Q4", "IMPROVE", ("A", None), _NO, _NO, _NO),
    ("2026Q4", "IMPROVE", (None, None), _NO, _NO, _NO),
    ("2026Q4", "MOVE", ("A -> C", "A -> C"), _NO, _NO, _NO),
    ("2026Q4", "MOVE", ("A -> C?", "A -> C"), _YES, _NO, _NO),
    ("2026Q4", "MOVE", ("A -> C?", "A -> C?"), _YES, _NO, _NO),
    ("2026Q4", "MOVE", ("A -> C", "A -> B -> C"), _YES, _NO, _NO),
    ("2026Q4", "MOVE", ("A -> C", "B -> C"), _YES, _YES, _YES),
    ("2026Q4", "MOVE", ("A -> C", None), _NO, _NO, _NO),
    ("2026Q4", "MOVE", (None, None), _NO, _NO, _NO),
    ("2026Q4", "EXIT", ("A", "A"), _NO, _NO, _NO),
    ("2026Q4", "EXIT", ("A?", "A?"), _NO, _NO, _NO),
    ("2026Q4", "EXIT", ("A", "B"), _YES, _YES, _YES),
    ("2026Q4", "EXIT", ("A", None), _NO, _NO, _NO),
    ("2026Q4", "EXIT", (None, None), _NO, _NO, _NO),
    ("2026Q4", "OPEN", ("A", "A"), _NO, _NO, _NO),
    ("2026Q4", "OPEN", ("A", "B"), _NO, _NO, _NO),
    ("2026Q4", "OPEN", ("A", None), _NO, _NO, _NO),
    ("2026Q4", "OPEN", (None, None), _NO, _NO, _NO),
    ("2026Q4", "DEFER", ("A", "A"), _NO, _NO, _NO),
    ("2026Q4", "DEFER", ("A", "B"), _NO, _NO, _NO),
    ("2026Q4", "DEFER", ("A", None), _NO, _NO, _NO),
    ("2026Q4", "DEFER", (None, None), _NO, _NO, _NO),
]


def _stored_option(period_key: str, action: str, lease_id: str | None) -> ActionOption:
    defer = action == "DEFER"
    option = ActionOption(
        entity_id=OWNED_STORE,
        action=NetworkAction.KEEP if defer else NetworkAction(action),
        expected_gross_margin=0.0 if defer else 100.0,
        budget_cost=0.0,
        risk_score=0.1,
        period_key=period_key,
        destination_site_id="C" if action == "MOVE" else None,
        source_snapshot_ids=("snap-1",),
        notes=("defer_candidate_site",) if defer else (),
    )
    if lease_id is None:
        return option
    measured = not lease_id.endswith("?")
    return replace(
        option,
        lease_admissibility=LeaseAdmissibilityResult(
            entity_id=lease_id.removesuffix("?"),
            action=option.action,
            status=(
                LeaseAdmissibilityStatus.FEASIBLE
                if measured
                else LeaseAdmissibilityStatus.UNMEASURED
            ),
            fail_closed_triggered=not measured,
            adjusted_budget_cost=0.0 if measured else None,
            overlap_window_days=None,
            reason="recorded evaluation",
            evidence_snapshot_id="lease-1",
            is_simulated=False,
            base_budget_cost=0.0,
        ),
    )


@pytest.mark.parametrize("period_key", ["", "2026Q4"], ids=["no-period", "period"])
def test_repeated_options_are_read_solved_and_submitted_as_tabulated(
    native_owner,  # noqa: F811
    period_key: str,
) -> None:
    rows = [row for row in _DUPLICATE_OPTIONS if row[0] == period_key]
    # Every action is tabulated with the same, different and missing lease ids.
    assert {row[1] for row in rows} == {"KEEP", "IMPROVE", "MOVE", "EXIT", "OPEN", "DEFER"}
    base = _draft("base", _constraints(), tenant_id=OWNER_TENANT)
    constraints = NetPlanConstraints(max_budget=500_000.0)
    clean = {OWNED_STORE: (_stored_option(period_key, "KEEP", "A"),)}
    clean_result = solve_network_plan(
        options_by_entity=clean, constraints=constraints, isolate_process=False
    )
    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    repository = native_owner.netplan(OWNER_TENANT)

    for number, (_, action, leases, readable, solvable, submits) in enumerate(rows):
        first, second = (_stored_option(period_key, action, lease) for lease in leases)
        for order, pair in (("", (first, second)), ("-reversed", (second, first))):
            label = (action, leases, order)
            scenario_id = f"row-{number}{order}"
            options = {OWNED_STORE: pair}
            scenario = replace(
                base,
                scenario_id=scenario_id,
                planning_horizon="2026Q4",
                status=NetPlanScenarioStatus.SOLVED,
                options_by_entity=options,
                constraints=constraints,
            )
            repository.save_scenario(scenario)
            assert repository.get_solve(scenario_id) is None

            detail = client.get(f"{path}/{scenario_id}", headers=owner_headers())
            listed = client.get(path, headers=owner_headers())
            expected = 200 if readable else 500
            assert (detail.status_code, listed.status_code) == (expected, expected), label
            if readable:
                stored = [option.to_dict() for option in pair]
                assert detail.json()["options_by_entity"] == {OWNED_STORE: stored}, label
                assert listed.json()["items"][-1]["options_by_entity"] == {
                    OWNED_STORE: stored
                }, label

            if solvable:
                result = solve_network_plan(
                    options_by_entity=options, constraints=constraints, isolate_process=False
                )
                assert (
                    validate_network_plan_solve_result(
                        options_by_entity=options, constraints=constraints, solve_result=result
                    )
                    == ()
                ), label
            else:
                with pytest.raises(ValueError, match="duplicate"):
                    solve_network_plan(
                        options_by_entity=options, constraints=constraints, isolate_process=False
                    )
                with pytest.raises(ValueError, match="duplicate"):
                    validate_network_plan_solve_result(
                        options_by_entity=options,
                        constraints=constraints,
                        solve_result=clean_result,
                    )

            if submits:
                accepted = client.post(
                    f"{path}/{scenario_id}/submit",
                    headers=owner_headers(key=f"submit-{scenario_id}"),
                    json={"reason": "submit distinct origins"},
                )
                assert accepted.status_code == 200, (label, accepted.text)
                assert (
                    repository.get_scenario(scenario_id).status
                    is NetPlanScenarioStatus.PENDING_APPROVAL
                ), label
            else:
                _assert_submit_changes_nothing(native_owner, scenario_id, "duplicate")
            # Leave the list readable for the next row.
            repository.save_scenario(replace(scenario, options_by_entity=clean))


@pytest.mark.parametrize("defect", ["mismatch", "duplicate", "mixed-periods"])
def test_corrupt_scenario_without_solve_refuses_commands_before_save_or_audit(
    native_owner,  # noqa: F811
    defect: str,
) -> None:
    _register_recorded_ids(native_owner)
    repository = native_owner.netplan(OWNER_TENANT)
    base = _draft("clean-base", _constraints(), tenant_id=OWNER_TENANT)
    opts = tuple(
        replace(option, entity_id=OWNED_STORE)
        for option in base.options_by_entity["store-001"]
    )
    if defect == "mismatch":
        bad_opts = (replace(opts[0], entity_id="WRONG-STORE"), *opts[1:])
        expected_msg = "does not match domain"
    elif defect == "mixed-periods":
        kept = next(option for option in opts if option.action is NetworkAction.KEEP)
        improved = next(option for option in opts if option.action is NetworkAction.IMPROVE)
        bad_opts = (replace(kept, period_key="2026Q4"), replace(improved, period_key=""))
        expected_msg = "mixed blank"
    else:
        bad_opts = (*opts, opts[0])
        expected_msg = "duplicate"

    path = "/api/v1/netplan/scenarios"
    client = native_owner.client
    service = NetPlanService(repository=repository)

    # (a) SOLVED corrupt scenario with NO solve record: POST /submit -> 422, status & audit unchanged.
    submit_id = f"corrupt-no-solve-submit-{defect}"
    corrupt_solved = replace(
        base,
        scenario_id=submit_id,
        status=NetPlanScenarioStatus.SOLVED,
        options_by_entity={OWNED_STORE: bad_opts},
    )
    repository.save_scenario(corrupt_solved)
    assert repository.get_solve(submit_id) is None
    before_submit = repository.get_scenario(submit_id)
    for read_path in (path, f"{path}/{submit_id}"):
        assert client.get(read_path, headers=owner_headers("creator")).status_code == 500
    before_audit_ids = {event.event_id for event in native_owner.audit.list_events()}

    resp = client.post(
        f"{path}/{submit_id}/submit",
        headers=owner_headers("creator", key=f"submit-{submit_id}"),
        json={"actor": "creator", "reason": "submit corrupt no solve"},
    )
    assert resp.status_code == 422, resp.text
    assert expected_msg in resp.json()["detail"]
    assert repository.get_scenario(submit_id) == before_submit
    new_events = [
        event
        for event in native_owner.audit.list_events()
        if event.event_id not in before_audit_ids
    ]
    assert not any(
        event.event_type == "netplan.submitted.v1" or event.outcome == "accepted"
        for event in new_events
    )
    _assert_value_error(lambda: service.submit_for_approval(submit_id), expected_msg)
    assert repository.get_scenario(submit_id) == before_submit

    # (b) PENDING_APPROVAL corrupt scenario with NO solve record: reject decision -> 422, unchanged.
    decide_id = f"corrupt-no-solve-decide-{defect}"
    corrupt_pending = replace(
        corrupt_solved,
        scenario_id=decide_id,
        status=NetPlanScenarioStatus.PENDING_APPROVAL,
    )
    repository.save_scenario(corrupt_pending)
    before_decide = repository.get_scenario(decide_id)
    before_decide_audit = {event.event_id for event in native_owner.audit.list_events()}
    decide_resp = client.post(
        f"{path}/{decide_id}/decide",
        headers=owner_headers("creator", key=f"decide-{decide_id}"),
        json={"actor_id": "creator", "reason": "reject corrupt", "decision": "rejected"},
    )
    assert decide_resp.status_code == 422, decide_resp.text
    assert expected_msg in decide_resp.json()["detail"]
    assert repository.get_scenario(decide_id) == before_decide
    assert not any(
        event.event_type == "netplan.rejected.v1" or event.outcome == "accepted"
        for event in native_owner.audit.list_events()
        if event.event_id not in before_decide_audit
    )

    # (c) OUTCOME_OBSERVED corrupt scenario with NO solve record: close -> 422, unchanged.
    close_id = f"corrupt-no-solve-close-{defect}"
    corrupt_outcome = replace(
        corrupt_solved,
        scenario_id=close_id,
        status=NetPlanScenarioStatus.OUTCOME_OBSERVED,
    )
    repository.save_scenario(corrupt_outcome)
    before_close = repository.get_scenario(close_id)
    before_close_audit = {event.event_id for event in native_owner.audit.list_events()}
    close_resp = client.post(
        f"{path}/{close_id}/close",
        headers=owner_headers("creator", key=f"close-{close_id}"),
        json={"actor": "creator", "reason": "close corrupt"},
    )
    assert close_resp.status_code == 422, close_resp.text
    assert expected_msg in close_resp.json()["detail"]
    assert repository.get_scenario(close_id) == before_close
    assert not any(
        event.event_type == "netplan.closed.v1" or event.outcome == "accepted"
        for event in native_owner.audit.list_events()
        if event.event_id not in before_close_audit
    )
