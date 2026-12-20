from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes.operator_modules.network_rebalance import (
    create_network_rebalance_sub_router,
)
from modules.netplan import (
    ActionOption,
    ConstraintClass,
    FixedManagementApprovalReceiptVerifier,
    InMemoryNetPlanRepository,
    InvalidNetPlanTransitionError,
    ManagementApprovalReceipt,
    ManagementBaselineInput,
    NetPlanConstraintDisclosureError,
    NetPlanProductionExecutor,
    NetPlanScenario,
    NetPlanScenarioStatus,
    NetPlanService,
    NetworkAction,
    compute_solver_problem_hash,
)
from modules.opsboard.application.network_rebalance import (
    NetworkRebalancePolicyError,
    NetworkRebalanceService,
)
from shared.governance import (
    InMemoryDecisionPolicyRepository,
    default_netplan_disclosure_policy,
)
from shared.infrastructure.persistence import DurableNetPlanRepository
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from solver.netplan import NetPlanConstraints
from solver.netplan.optimizer import _action_signature_for_actions, _is_multiperiod_domain

TENANT_ID = "tenant-e2e-disclosure"
MOMENT = datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)
AUTHORISED_ROLE = "network-planning-authority"
APPROVAL_PRINCIPAL = "principal://network-planning-authority"
APPROVAL_SOURCE = "test://management-approval"
RECEIPT_ID = "receipt-e2e-001"


class _FakeAvmCase:
    def __init__(self, store_id: str, case_id: str = "CASE-101") -> None:
        self.store_id = store_id
        self.case_id = case_id


class _FakeAvmReport:
    def __init__(self, case_id: str) -> None:
        self.case_id = case_id
        self.model_version = "avm-rebalance-income-market-v1.0.0"
        self.feature_version = "avm-features-v1.0.0"


class _FakeAvmRepo:
    def __init__(self, cases: list[_FakeAvmCase] | None = None) -> None:
        self._cases = cases or [_FakeAvmCase("STORE-101")]

    def list_cases(self) -> list[Any]:
        return self._cases

    def latest_report(self, case_id: str) -> Any:
        """The canonical snapshot path reads model provenance off the AVM case.

        Present so the GET route can be exercised at all; the disclosure claims
        under test are about the NetPlan half of the payload, and this side is
        only required to be well-formed.
        """
        return next(
            (_FakeAvmReport(case.case_id) for case in self._cases if case.case_id == case_id),
            None,
        )


def _options() -> dict[str, tuple[ActionOption, ...]]:
    return {
        "STORE-101": (
            ActionOption(
                entity_id="STORE-101",
                action=NetworkAction.KEEP,
                expected_gross_margin=500_000.0,
                budget_cost=0.0,
                risk_score=0.10,
                capacity_delta=0,
                source_snapshot_ids=("network-store-101",),
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
            ),
            ActionOption(
                entity_id="STORE-101",
                action=NetworkAction.IMPROVE,
                expected_gross_margin=590_000.0,
                budget_cost=140_000.0,
                risk_score=0.18,
                capacity_delta=0,
                source_snapshot_ids=("network-store-101",),
                construction_days=12.0,
                equipment_units=3.0,
                labour_headcount=2.0,
                coverage_delta=0.0,
            ),
        ),
        "CANDIDATE-A": (
            ActionOption(
                entity_id="CANDIDATE-A",
                action=NetworkAction.OPEN,
                expected_gross_margin=260_000.0,
                budget_cost=190_000.0,
                risk_score=0.22,
                capacity_delta=1,
                source_snapshot_ids=("sitescore-candidate-a",),
                construction_days=20.0,
                equipment_units=4.0,
                labour_headcount=6.0,
                coverage_delta=3.0,
                dilution_zone_id="zone-north",
            ),
            ActionOption(
                entity_id="CANDIDATE-A",
                action=NetworkAction.KEEP,
                expected_gross_margin=0.0,
                budget_cost=0.0,
                risk_score=0.0,
                capacity_delta=0,
                source_snapshot_ids=("sitescore-candidate-a",),
                notes=("defer_candidate_site",),
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
            ),
        ),
    }


def _fully_modelled_constraints(**overrides: object) -> NetPlanConstraints:
    values: dict[str, object] = {
        "max_budget": 420_000,
        "max_construction_days": 60.0,
        "max_equipment_units": 12.0,
        "max_labour_headcount": 20.0,
        "min_coverage_delta": 1.0,
        "max_open_per_dilution_zone": 2,
    }
    values.update(overrides)
    return NetPlanConstraints(**values)  # type: ignore[arg-type]


def _build_scenario(
    *,
    scenario_id: str,
    constraints: NetPlanConstraints,
) -> NetPlanScenario:
    return NetPlanScenario.create(
        tenant_id=TENANT_ID,
        scenario_name=f"NetPlan E2E Scenario {scenario_id}",
        planning_horizon="2026Q3",
        options_by_entity=_options(),
        constraints=constraints,
        scenario_id=scenario_id,
        correlation_id="corr-disclosure-e2e",
        created_at=MOMENT,
    )


def _build_verifier(
    scenario: NetPlanScenario,
    solve: Any,
    *,
    receipt_id: str = RECEIPT_ID,
    principal_role: str = AUTHORISED_ROLE,
    selected_candidate_id: str | None = None,
) -> FixedManagementApprovalReceiptVerifier:
    candidate_id = selected_candidate_id or scenario.scenario_id
    if candidate_id == scenario.scenario_id:
        selected_actions = tuple(solve.result.selected_actions)
    else:
        prefix = f"{scenario.scenario_id}:alternative:"
        assert candidate_id.startswith(prefix)
        index = int(candidate_id[len(prefix) :]) - 1
        selected_actions = tuple(solve.result.alternatives[index].actions)
    actions_by_entity = {
        entity_id: NetworkAction(action)
        for entity_id, action in _action_signature_for_actions(
            selected_actions, is_multiperiod=_is_multiperiod_domain(scenario.options_by_entity)
        )
    }
    source_snapshot_ids = tuple(
        sorted(
            {
                snapshot_id
                for action in selected_actions
                for snapshot_id in action.source_snapshot_ids
            }
        )
    )
    baseline = ManagementBaselineInput(
        baseline_id=scenario.scenario_id,
        baseline_name=scenario.scenario_name,
        scenario_id=scenario.scenario_id,
        actions_by_entity=actions_by_entity,
        approval_receipt_id=receipt_id,
        source_snapshot_ids=source_snapshot_ids,
        scope=f"tenant:{TENANT_ID}",
        release_id=scenario.planning_horizon,
    )
    receipt = ManagementApprovalReceipt(
        receipt_id=receipt_id,
        source_system=APPROVAL_SOURCE,
        principal_id=APPROVAL_PRINCIPAL,
        principal_role=principal_role,
        decision="APPROVED",
        approval_reference_id="APR-NETPLAN-DISCLOSURE-001",
        issued_at="2026-06-01T00:00:00Z",
        expires_at="2026-12-31T00:00:00Z",
        scenario_id=scenario.scenario_id,
        baseline_id=scenario.scenario_id,
        baseline_name=scenario.scenario_name,
        scope=baseline.scope,
        release_id=baseline.release_id,
        policy_version=scenario.constraints.policy_version,
        actions_by_entity=actions_by_entity,
        source_snapshot_ids=source_snapshot_ids,
        baseline_content_hash=baseline.compute_canonical_hash(constraints=scenario.constraints),
        solver_problem_hash=compute_solver_problem_hash(
            scenario.options_by_entity,
            scenario.constraints,
            100_000.0,
            solve.alternative_limit,
            scenario.model_version,
        ),
        receipt_hash="",
    )
    receipt = replace(receipt, receipt_hash=receipt.compute_receipt_hash())
    return FixedManagementApprovalReceiptVerifier(
        receipts={receipt.receipt_id: receipt},
        source_system=APPROVAL_SOURCE,
        principal_id=APPROVAL_PRINCIPAL,
        principal_role=principal_role,
        clock=lambda: MOMENT,
    )


def _attach_verifier(
    service: NetPlanService,
    scenario: NetPlanScenario,
    solve: Any,
    *,
    receipt_id: str = RECEIPT_ID,
    principal_role: str = AUTHORISED_ROLE,
    selected_candidate_id: str | None = None,
) -> FixedManagementApprovalReceiptVerifier:
    """Install the management approval authority the way composition does.

    Returned as well as attached so a test can give the same authority to the
    Operator service: the Operator submit path does not mint its own signature,
    it asks `NetPlanService` for one, and both must be looking at the same
    receipt for that to mean anything.
    """
    verifier = _build_verifier(
        scenario,
        solve,
        receipt_id=receipt_id,
        principal_role=principal_role,
        selected_candidate_id=selected_candidate_id,
    )
    service.approval_verifier = verifier
    return verifier


def test_e2e_production_solve_to_operator_projection_and_durable_approval_receipt() -> None:
    """E2E test verifying:
    1. Production-required CP-SAT solve with all 6 caps models 6 classes, leaving LEASE & SEQUENCING unmodelled.
    2. OpsBoard NetworkRebalanceService projects the exact 8-class partition.
    3. Operator UI API responds with full modelled/unmodelled disclosure contracts.
    4. Operator acknowledgement is recorded with cryptographic receipt hash.
    5. Final decision produces durable ApprovalRecord with disclosure bindings and integrity verification.
    """
    repo = InMemoryNetPlanRepository()
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )

    scenario = _build_scenario(
        scenario_id="SCENARIO-E2E-PROD-001",
        constraints=_fully_modelled_constraints(),
    )
    repo.save_scenario(scenario)

    executor = NetPlanProductionExecutor()
    service = NetPlanService(
        repository=repo,
        policy_repository=policy_repo,
        production_executor=executor,
    )

    # Step 1: OpsBoard service projection performs canonical solve
    rebalance_service = NetworkRebalanceService(
        netplan_repository=repo,
        netplan_production_executor=executor,
        netplan_policy_repository=policy_repo,
        avm_repository=_FakeAvmRepo(),
        tenant_id=TENANT_ID,
        require_canonical=True,
    )

    # Initialize store
    rebalance_service._store("STORE-101")["status"] = "avmready"

    solve_res = rebalance_service.solve_netplan(
        store_id="STORE-101",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-e2e-solve",
        correlation_id="corr-e2e-solve",
    )

    # Step 2: Verify solver result partition in repo
    solve = repo.get_solve(scenario.scenario_id)
    assert solve is not None
    assert solve.problem_hash is not None
    assert len(solve.problem_hash) == 64

    assert set(solve.result.modelled_constraint_classes) == {
        ConstraintClass.CAPITAL,
        ConstraintClass.CONSTRUCTION,
        ConstraintClass.EQUIPMENT,
        ConstraintClass.LABOUR,
        ConstraintClass.COVERAGE,
        ConstraintClass.DILUTION,
    }
    assert set(solve.result.unmodelled_constraint_classes) == {
        ConstraintClass.LEASE,
        ConstraintClass.SEQUENCING,
    }

    scenarios = solve_res["store"]["netPlanScenarios"]
    assert len(scenarios) >= 2, "the production solve must expose a primary and an alternative"
    primary_scenario = scenarios[0]

    # Verify partition contract in OpsBoard projection
    for projected_scenario in scenarios:
        assert set(projected_scenario["modelledConstraintClasses"]) == {
            "CAPITAL",
            "CONSTRUCTION",
            "EQUIPMENT",
            "LABOUR",
            "COVERAGE",
            "DILUTION",
        }
        assert set(projected_scenario["unmodelledConstraintClasses"]) == {
            "LEASE",
            "SEQUENCING",
        }
        assert (
            projected_scenario["modelled_constraint_classes"]
            == projected_scenario["modelledConstraintClasses"]
        )
        assert (
            projected_scenario["unmodelled_constraint_classes"]
            == projected_scenario["unmodelledConstraintClasses"]
        )

    # Step 3: the projection also carries the submit gate's own classification,
    # resolved from the registered policy. The console renders this rather than
    # re-deriving the split, so it cannot offer a signature the server refuses.
    assert primary_scenario["blockedConstraintClasses"] == []
    assert set(primary_scenario["acknowledgeableConstraintClasses"]) == {
        "LEASE",
        "SEQUENCING",
    }
    assert primary_scenario["disclosurePolicyVersionId"] == (
        default_netplan_disclosure_policy(tenant_id=TENANT_ID).policy_version_id
    )

    # Step 4: Operator scenario selection
    select_res = rebalance_service.select_scenario(
        store_id="STORE-101",
        scenario_id=primary_scenario["id"],
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-e2e-select",
        correlation_id="corr-e2e-select",
    )
    assert select_res["store"]["selectedScenarioId"] == primary_scenario["id"]

    # Step 5: the same management approval authority is given to both services.
    # The Operator submit path signs through NetPlanService rather than minting
    # its own acknowledgement, so this is the single source of authority for the
    # whole flow.
    verifier = _attach_verifier(service, scenario, solve, receipt_id=RECEIPT_ID)
    rebalance_service.netplan_approval_verifier = verifier

    # Step 6: Operator submit review. The acknowledgement is produced by this one
    # call -- a submission that reached Govern without a durable receipt behind
    # it is the gap this task closes.
    ack_reason = "租約條件已由商務處完成線下簽核；Q1-Q2 時序排程已與工程團隊確認。"
    submit_res = rebalance_service.submit_review(
        store_id="STORE-101",
        reason="Move scenario verified with CP-SAT and submitted for Govern review",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-e2e-submit",
        correlation_id="corr-e2e-submit",
        acknowledged_classes=["LEASE", "SEQUENCING"],
        acknowledgement_reason=ack_reason,
        acknowledgement_actor_id=APPROVAL_PRINCIPAL,
        approval_receipt_id=RECEIPT_ID,
    )

    assert submit_res["store"]["status"] == "pendingapproval"
    approval = submit_res["governApproval"]
    assert approval["id"].startswith("APR-NET-")
    assert approval["modelledConstraintClasses"] == primary_scenario["modelledConstraintClasses"]
    assert (
        approval["unmodelledConstraintClasses"] == primary_scenario["unmodelledConstraintClasses"]
    )
    assert approval["blockedConstraintClasses"] == []
    assert set(approval["acknowledgedConstraintClasses"]) == {"LEASE", "SEQUENCING"}
    assert approval["acknowledgementReason"] == ack_reason
    assert approval["disclosurePolicyVersionId"] == (
        default_netplan_disclosure_policy(tenant_id=TENANT_ID).policy_version_id
    )
    # Authority on the approval is the role the verified receipt carried, not the
    # requester's own `actorRoleId`.
    assert approval["disclosureAcknowledgedByRole"] == AUTHORISED_ROLE
    assert approval["disclosureAcknowledgedBy"] == APPROVAL_PRINCIPAL
    assert approval["disclosureApprovalReceiptId"] == RECEIPT_ID
    assert approval["disclosureSolverProblemHash"] == solve.problem_hash

    # The Operator submission left a durable, sealed receipt in the NetPlan
    # repository -- not a field on an in-memory approval row.
    stored = repo.list_disclosure_acknowledgements(scenario.scenario_id)
    assert len(stored) == 1
    ack = stored[0]
    assert ack.acknowledgement_id == approval["disclosureAcknowledgementId"]
    assert ack.scenario_id == scenario.scenario_id
    assert ack.solver_problem_hash == solve.problem_hash
    assert ack.actor_role == AUTHORISED_ROLE
    assert ack.reason == ack_reason
    assert set(ack.acknowledged_classes) == {ConstraintClass.LEASE, ConstraintClass.SEQUENCING}

    # Verify cryptographic receipt hash
    assert ack.integrity_verified is True
    assert ack.receipt_hash == ack.compute_receipt_hash()

    # Step 7: Final decision produces durable ApprovalRecord with disclosure bindings
    decide_result = service.decide(
        scenario_id=scenario.scenario_id,
        decision="approved",
        reason="治理中心核准：所有 6 項硬限制經 CP-SAT 求解驗證，未建模之 LEASE 與 SEQUENCING 經授權主管具名簽核收據存查。",
        actor_id=APPROVAL_PRINCIPAL,
        approval_receipt_id="receipt-e2e-001",
        decided_at=MOMENT,
    )

    approval_record = decide_result
    assert approval_record is not None
    assert approval_record.decision == "approved"
    assert approval_record.disclosure_acknowledgement_id == ack.acknowledgement_id
    assert approval_record.disclosure_policy_version_id == ack.policy_version_id
    assert approval_record.acknowledged_constraint_classes == (
        ConstraintClass.LEASE,
        ConstraintClass.SEQUENCING,
    )
    assert approval_record.authentic_approval_verified is True


def test_e2e_blocked_unmodelled_classes_fail_closed_at_operator_submission_boundary() -> None:
    """Verify that a scenario with blocked unmodelled classes (e.g. CAPITAL only, missing CONSTRUCTION cap)
    fails closed:
    - NetworkRebalanceService.submit_review blocks submission.
    - NetPlanService.acknowledge_unmodelled_constraints refuses to sign blocked classes.
    """
    repo = InMemoryNetPlanRepository()
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )

    # Only budget cap provided -> CONSTRUCTION, EQUIPMENT, etc. are unmodelled and BLOCKED
    capital_only_constraints = NetPlanConstraints(max_budget=420_000)
    scenario = _build_scenario(
        scenario_id="SCENARIO-E2E-BLOCKED-001",
        constraints=capital_only_constraints,
    )
    repo.save_scenario(scenario)

    executor = NetPlanProductionExecutor()
    service = NetPlanService(
        repository=repo,
        policy_repository=policy_repo,
        production_executor=executor,
    )

    rebalance_service = NetworkRebalanceService(
        netplan_repository=repo,
        netplan_production_executor=executor,
        netplan_policy_repository=policy_repo,
        avm_repository=_FakeAvmRepo(),
        tenant_id=TENANT_ID,
        require_canonical=True,
    )

    rebalance_service._store("STORE-101")["status"] = "avmready"

    solve_res = rebalance_service.solve_netplan(
        store_id="STORE-101",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-blocked-solve",
        correlation_id="corr-blocked-solve",
    )

    solve = repo.get_solve(scenario.scenario_id)
    assert solve is not None
    assert solve.result.modelled_constraint_classes == (ConstraintClass.CAPITAL,)
    assert ConstraintClass.CONSTRUCTION in solve.result.unmodelled_constraint_classes

    # The console is told these classes block before anyone tries to submit, so
    # the acknowledgement form is never offered for them.
    projected = solve_res["store"]["netPlanScenarios"][0]
    assert set(projected["blockedConstraintClasses"]) == {
        "CONSTRUCTION",
        "EQUIPMENT",
        "LABOUR",
        "COVERAGE",
        "DILUTION",
    }
    assert set(projected["acknowledgeableConstraintClasses"]) == {"LEASE", "SEQUENCING"}

    selected_id = solve_res["store"]["netPlanScenarios"][0]["id"]
    rebalance_service.select_scenario(
        store_id="STORE-101",
        scenario_id=selected_id,
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-blocked-select",
        correlation_id="corr-blocked-select",
    )

    # 1. OpsBoard submit_review must raise NetworkRebalancePolicyError
    with pytest.raises(NetworkRebalancePolicyError) as exc_info:
        rebalance_service.submit_review(
            store_id="STORE-101",
            reason="Trying to submit blocked scenario",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-blocked-submit",
            correlation_id="corr-blocked-submit",
        )
    message = str(exc_info.value)
    assert "CONSTRUCTION" in message
    assert "does not permit acknowledging" in message
    assert default_netplan_disclosure_policy(tenant_id=TENANT_ID).policy_version_id in message
    assert rebalance_service._store("STORE-101")["status"] == "netplanreview"
    assert repo.list_disclosure_acknowledgements(scenario.scenario_id) == []

    # Naming the blocked classes explicitly does not open a second door: the
    # refusal is on the disclosure, not on whether the submitter asked nicely.
    with pytest.raises(NetworkRebalancePolicyError):
        rebalance_service.submit_review(
            store_id="STORE-101",
            reason="Trying to submit blocked scenario with an acknowledgement",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-blocked-submit-ack",
            correlation_id="corr-blocked-submit-ack",
            acknowledged_classes=[
                "CONSTRUCTION",
                "EQUIPMENT",
                "LABOUR",
                "COVERAGE",
                "DILUTION",
                "LEASE",
                "SEQUENCING",
            ],
            acknowledgement_reason="線下已確認，請放行",
            acknowledgement_actor_id=APPROVAL_PRINCIPAL,
            approval_receipt_id="receipt-e2e-002",
        )

    # 2. NetPlanService acknowledge_unmodelled_constraints must refuse acknowledging blocked classes
    _attach_verifier(service, scenario, solve, receipt_id="receipt-e2e-002")
    service.submit_for_approval(scenario.scenario_id, occurred_at=MOMENT)
    with pytest.raises(NetPlanConstraintDisclosureError) as ack_exc:
        service.acknowledge_unmodelled_constraints(
            scenario_id=scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="Trying to waive construction cap",
            acknowledged_classes=["CONSTRUCTION"],
            approval_receipt_id="receipt-e2e-002",
            acknowledged_at=MOMENT,
        )
    assert "cannot acknowledge CONSTRUCTION under policy" in str(ack_exc.value)


def test_e2e_operator_submission_refuses_unsigned_or_unauthorised_acknowledgement() -> None:
    """The Operator boundary itself enforces the acknowledgement contract.

    Each refusal below was reachable while the submit path carried its own copy
    of the rule: it recorded `actorRoleId` without checking it, reused the
    submission reason as the acknowledgement reason, and filled in the class
    list on the caller's behalf. Any one of those produces a Govern approval
    that looks signed and is not.
    """
    repo = InMemoryNetPlanRepository()
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )
    scenario = _build_scenario(
        scenario_id="SCENARIO-E2E-OPERATOR-ACK-001",
        constraints=_fully_modelled_constraints(),
    )
    repo.save_scenario(scenario)

    executor = NetPlanProductionExecutor()
    rebalance_service = NetworkRebalanceService(
        netplan_repository=repo,
        netplan_production_executor=executor,
        netplan_policy_repository=policy_repo,
        avm_repository=_FakeAvmRepo(),
        tenant_id=TENANT_ID,
        require_canonical=True,
    )
    rebalance_service._store("STORE-101")["status"] = "avmready"
    solve_res = rebalance_service.solve_netplan(
        store_id="STORE-101",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-ack-solve",
        correlation_id="corr-ack-solve",
    )
    solve = repo.get_solve(scenario.scenario_id)
    assert solve is not None
    rebalance_service.select_scenario(
        store_id="STORE-101",
        scenario_id=solve_res["store"]["netPlanScenarios"][0]["id"],
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-ack-select",
        correlation_id="corr-ack-select",
    )
    rebalance_service.netplan_approval_verifier = _build_verifier(
        scenario, solve, receipt_id="receipt-e2e-operator"
    )

    def _submit(**overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "store_id": "STORE-101",
            "reason": "Submitted for Govern review",
            "actor_role_id": "expansionManager",
            "actor_name": "王若寧",
            "idempotency_key": None,
            "correlation_id": "corr-ack-submit",
            "acknowledged_classes": ["LEASE", "SEQUENCING"],
            "acknowledgement_reason": "租約與排程風險已於線下確認。",
            "acknowledgement_actor_id": APPROVAL_PRINCIPAL,
            "approval_receipt_id": "receipt-e2e-operator",
        }
        payload.update(overrides)
        return rebalance_service.submit_review(**payload)

    # 1. No named classes: an "acknowledge whatever is outstanding" submission.
    with pytest.raises(NetworkRebalancePolicyError) as exc_unnamed:
        _submit(acknowledged_classes=None)
    assert "naming each class" in str(exc_unnamed.value)

    # 2. Naming only part of the disclosure leaves the rest silently unsigned.
    with pytest.raises(NetworkRebalancePolicyError) as exc_partial:
        _submit(acknowledged_classes=["LEASE"])
    assert "SEQUENCING" in str(exc_partial.value)

    # 3. The acknowledgement reason does not fall back to the submission reason.
    with pytest.raises(NetworkRebalancePolicyError) as exc_reason:
        _submit(acknowledgement_reason="   ")
    assert "requires its own reason" in str(exc_reason.value)

    # 4. No receipt means no established authority.
    with pytest.raises(NetworkRebalancePolicyError) as exc_receipt:
        _submit(approval_receipt_id=None)
    assert "management approval receipt" in str(exc_receipt.value)

    # 5. A principal who is not the one the receipt names cannot sign for it,
    #    however authoritative the role they put on their own request.
    with pytest.raises(NetworkRebalancePolicyError) as exc_actor:
        _submit(acknowledgement_actor_id="principal://someone-else")
    assert "does not match the verified approval principal" in str(exc_actor.value)

    # 6. A receipt whose principal holds no acknowledging authority is refused
    #    even though every field of the submission is well formed.
    rebalance_service.netplan_approval_verifier = _build_verifier(
        scenario,
        solve,
        receipt_id="receipt-e2e-operator",
        principal_role="expansion-manager",
    )
    with pytest.raises(NetworkRebalancePolicyError) as exc_role:
        _submit()
    assert "not authorised to acknowledge" in str(exc_role.value)

    # 7. A solve with nothing outstanding cannot absorb an acknowledgement
    #    either: silently dropping the named classes would record a signature
    #    that no later reader could locate.
    projected_scenario = rebalance_service._store("STORE-101")["netPlanScenarios"][0]
    projected_scenario["unmodelledConstraintClasses"] = []
    projected_scenario["unmodelled_constraint_classes"] = []
    with pytest.raises(NetworkRebalancePolicyError) as exc_nothing:
        _submit(acknowledged_classes=["LEASE"])
    assert "omits required constraint classes" in str(exc_nothing.value)

    # None of the refusals advanced the store or left a partial receipt behind.
    assert rebalance_service._store("STORE-101")["status"] == "netplanreview"
    assert repo.list_disclosure_acknowledgements(scenario.scenario_id) == []


def test_e2e_acknowledgement_requires_authorized_role_and_non_empty_reason() -> None:
    """Verify acknowledgement safeguards:
    - Empty reason is rejected.
    - Unauthorized role is rejected.
    - Cannot sign for classes that were actually modelled.
    """
    repo = InMemoryNetPlanRepository()
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )

    scenario = _build_scenario(
        scenario_id="SCENARIO-E2E-SAFEGUARD-001",
        constraints=_fully_modelled_constraints(),
    )
    repo.save_scenario(scenario)

    executor = NetPlanProductionExecutor()
    service = NetPlanService(
        repository=repo,
        policy_repository=policy_repo,
        production_executor=executor,
    )

    solve = service.solve(scenario.scenario_id, solved_at=MOMENT)
    _attach_verifier(service, scenario, solve, receipt_id="receipt-e2e-003")
    service.submit_for_approval(scenario.scenario_id, occurred_at=MOMENT)

    # 1. Empty / whitespace reason rejected
    with pytest.raises(NetPlanConstraintDisclosureError) as exc_reason:
        service.acknowledge_unmodelled_constraints(
            scenario_id=scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="   ",
            acknowledged_classes=["LEASE", "SEQUENCING"],
            approval_receipt_id="receipt-e2e-003",
            acknowledged_at=MOMENT,
        )
    assert "requires a reason" in str(exc_reason.value)

    # 2. Signing for already modelled class (CAPITAL) rejected
    with pytest.raises(NetPlanConstraintDisclosureError) as exc_modelled:
        service.acknowledge_unmodelled_constraints(
            scenario_id=scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="Valid reason",
            acknowledged_classes=["CAPITAL"],
            approval_receipt_id="receipt-e2e-003",
            acknowledged_at=MOMENT,
        )
    assert "cannot acknowledge CAPITAL under policy" in str(exc_modelled.value)


def _undisclosed_rebalance_service() -> NetworkRebalanceService:
    """A fixture-mode Operator surface whose selected scenario disclosed nothing.

    Built by emptying both halves of a seeded scenario's disclosure rather than
    by deleting the keys. Deleting them was already refused; carrying them as
    two empty lists is the shape that passed, because each half read as
    well-formed on its own.
    """
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )
    service = NetworkRebalanceService(
        netplan_policy_repository=policy_repo,
        tenant_id=TENANT_ID,
    )

    def _actor(step: str) -> dict[str, str]:
        return {
            "actor_role_id": "expansionManager",
            "actor_name": "王若寧",
            "idempotency_key": f"idem-undisclosed-{step}",
            "correlation_id": f"corr-undisclosed-{step}",
        }

    service.request_avm(store_id="RB-801", **_actor("avm-request"))
    service.complete_avm(store_id="RB-801", **_actor("avm-complete"))
    service.solve_netplan(store_id="RB-801", **_actor("solve"))
    service.select_scenario(store_id="RB-801", scenario_id="move", **_actor("select"))

    store = service._store("RB-801")
    scenarios = store["netPlanScenarios"]
    assert scenarios, "solved fixture store must carry scenarios to empty"
    for scenario in scenarios:
        for key in (
            "modelledConstraintClasses",
            "modelled_constraint_classes",
            "unmodelledConstraintClasses",
            "unmodelled_constraint_classes",
        ):
            scenario[key] = []
    assert store["selectedScenarioId"] == "move"
    return service


def test_e2e_empty_disclosure_sets_are_undeclared_not_fully_modelled() -> None:
    """A scenario declaring `[]` for both halves is undisclosed, not clean.

    The two assertions are one claim seen from both sides of the boundary: the
    projection the console renders and the gate the submission passes through
    must classify this scenario the same way. When they disagreed, the console
    drew a live submit button over a plan whose ODP-FR-NET-002 standing nothing
    had established.
    """
    service = _undisclosed_rebalance_service()

    snapshot = service.snapshot(selected_store_id="RB-801")
    store = next(row for row in snapshot["stores"] if row["id"] == "RB-801")
    projected = store["netPlanScenarios"]
    assert projected, "snapshot must still project the scenarios"
    for scenario in projected:
        # Not "nothing is blocked". The classification could not be made, and
        # the console reads this flag rather than inferring health from the two
        # empty lists next to it.
        assert scenario["disclosureUndeclared"] is True, scenario["id"]
        assert scenario["blockedConstraintClasses"] == []
        assert scenario["acknowledgeableConstraintClasses"] == []
        assert scenario["disclosurePolicyVersionId"] is None

    with pytest.raises(NetworkRebalancePolicyError) as exc:
        service.submit_review(
            store_id="RB-801",
            reason="submit an undisclosed plan",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-undisclosed-submit",
            correlation_id="corr-undisclosed-submit",
        )
    assert "neither modelled nor unmodelled" in str(exc.value)

    # The refusal has to be the absence of an approval, not an approval carrying
    # a refusal note. Govern reads this list.
    assert service.snapshot(selected_store_id="RB-801")["stores"][0]["status"] == "netplanreview"
    assert service._state["governApprovals"] == []


def test_e2e_undisclosed_scenario_cannot_be_submitted_by_naming_acknowledgements() -> None:
    """Naming classes to acknowledge does not repair a missing disclosure.

    The acknowledgement path is the one route by which an unmodelled class
    reaches Govern, so it is the route worth checking against a plan that never
    said which classes those are: a signature against an undisclosed solve names
    an exposure nobody can locate afterwards.
    """
    service = _undisclosed_rebalance_service()

    with pytest.raises(NetworkRebalancePolicyError) as exc:
        service.submit_review(
            store_id="RB-801",
            reason="submit an undisclosed plan with a signature attached",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-undisclosed-ack",
            correlation_id="corr-undisclosed-ack",
            acknowledged_classes=["LEASE", "SEQUENCING"],
            acknowledgement_reason="租約與時序風險由商務處承擔",
            acknowledgement_actor_id=APPROVAL_PRINCIPAL,
            approval_receipt_id=RECEIPT_ID,
        )
    assert "neither modelled nor unmodelled" in str(exc.value)
    assert service._state["governApprovals"] == []


def test_e2e_operator_submit_does_not_trust_a_partial_projected_disclosure() -> None:
    """A forged ``CAPITAL``/empty projection cannot bypass required classes.

    The Operator aggregate stores a projection for the console. It must not be
    able to turn a canonical solve that left LEASE/SEQUENCING unmodelled into a
    clean Govern submission by replacing the row's two disclosure lists.
    """
    scenario, repo, _netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-PROJECTED-DISCLOSURE-001",
        _fully_modelled_constraints(),
    )
    try:
        rebalance_service.solve_netplan(
            store_id="STORE-101",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-projected-disclosure-solve",
            correlation_id="corr-projected-disclosure-solve",
        )
        rebalance_service.select_scenario(
            store_id="STORE-101",
            scenario_id=scenario.scenario_id,
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-projected-disclosure-select",
            correlation_id="corr-projected-disclosure-select",
        )
        projected = rebalance_service._store("STORE-101")["netPlanScenarios"][0]
        projected["modelledConstraintClasses"] = ["CAPITAL"]
        projected["modelled_constraint_classes"] = ["CAPITAL"]
        projected["unmodelledConstraintClasses"] = []
        projected["unmodelled_constraint_classes"] = []

        snapshot_row = rebalance_service.snapshot(selected_store_id="STORE-101")["stores"][0][
            "netPlanScenarios"
        ][0]
        assert snapshot_row["disclosureUndeclared"] is True
        assert snapshot_row["modelledConstraintClasses"] == []
        assert snapshot_row["unmodelledConstraintClasses"] == []

        with pytest.raises(NetworkRebalancePolicyError) as exc_info:
            rebalance_service.submit_review(
                store_id="STORE-101",
                reason="attempt to submit a tampered disclosure",
                actor_role_id="expansionManager",
                actor_name="王若寧",
                idempotency_key="idem-projected-disclosure-submit",
                correlation_id="corr-projected-disclosure-submit",
            )
        assert "omits required constraint classes" in str(exc_info.value)
        assert repo.get_scenario(scenario.scenario_id).status.value == "solved"
        assert rebalance_service._state["governApprovals"] == []
    finally:
        if engine is not None:
            engine.close()


def _mount_operator_api(service: NetworkRebalanceService) -> TestClient:
    """The real Operator route module over `service`.

    Composed here rather than through `create_app` because the app-level
    composition builds a fixture-mode surface, and the claim under test is
    about the production CP-SAT one. Everything between the HTTP boundary and
    the service is the shipped code: the same router factory, the same request
    payload validation, the same response models, the same exception mapping.
    Permission dependencies are stubbed because authorisation is a different
    boundary with its own tests -- what must not be stubbed is the disclosure
    contract, which is exactly what these response models carry.
    """
    app = FastAPI()
    app.include_router(
        create_network_rebalance_sub_router(
            service,
            require_view_permission_fn=lambda: None,
            require_write_permission_fn=lambda: None,
            allow_reset=False,
        ),
        prefix="/api/v1/operator",
    )
    return TestClient(app)


def _canonical_surface(
    scenario_id: str,
    constraints: NetPlanConstraints,
    *,
    database_path: Path | None = None,
    scenario: NetPlanScenario | None = None,
) -> tuple[NetPlanScenario, Any, NetPlanService, NetworkRebalanceService, Any | None]:
    engine = SqliteEngine(database_path) if database_path is not None else None
    repo = (
        DurableNetPlanRepository(SqliteDocumentStore(engine))
        if engine is not None
        else InMemoryNetPlanRepository()
    )
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )
    scenario = scenario or _build_scenario(scenario_id=scenario_id, constraints=constraints)
    repo.save_scenario(scenario)

    executor = NetPlanProductionExecutor()
    service = NetPlanService(
        repository=repo,
        policy_repository=policy_repo,
        production_executor=executor,
        runtime_mode="production" if engine is not None else None,
    )
    rebalance_service = NetworkRebalanceService(
        netplan_repository=repo,
        netplan_production_executor=executor,
        netplan_policy_repository=policy_repo,
        avm_repository=_FakeAvmRepo(),
        tenant_id=TENANT_ID,
        require_canonical=True,
        runtime_mode="production" if engine is not None else None,
    )
    rebalance_service._store("STORE-101")["status"] = "avmready"
    return scenario, repo, service, rebalance_service, engine


DISCLOSURE_CONTRACT_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "../apps/web/features/operator/network/__tests__/fixtures"
    / "netplanDisclosureApiPayload.json"
).resolve()

# The fields the console reads off a scenario row to decide what a plan has
# been verified against. Compared as a whole rather than field by field, so
# that a field disappearing is a failure and not a silently skipped assertion.
_DISCLOSURE_CONTRACT_KEYS = (
    "id",
    "name",
    "isSystemRecommendation",
    "modelledConstraintClasses",
    "unmodelledConstraintClasses",
    # The console falls back to the snake_case spellings, so they are part of
    # the contract rather than a legacy alias the fixture may omit.
    "modelled_constraint_classes",
    "unmodelled_constraint_classes",
    "blockedConstraintClasses",
    "acknowledgeableConstraintClasses",
    "disclosurePolicyVersionId",
    "disclosureUndeclared",
)


def _disclosure_contract(store: dict[str, Any]) -> dict[str, Any]:
    return {
        "storeId": store["storeId"],
        "status": store["status"],
        "netPlanScenarios": [
            {key: row[key] for key in _DISCLOSURE_CONTRACT_KEYS}
            for row in store["netPlanScenarios"]
        ],
    }


def test_e2e_http_disclosure_payload_matches_the_console_test_fixture() -> None:
    """The contract the console is tested against is the one the API sends.

    `PlanGanttChart.test.tsx` renders `RebalancePanel` from this file, so a
    console test passing means the console handles *this* payload. Without this
    assertion that would be a claim about a literal someone typed next to the
    UI assertions, and the two sides of the HTTP boundary would agree with each
    other right up until the backend changed.

    Regenerate by running this module as a script:
        uv run --frozen python -m tests.integration.test_netplan_disclosure_ui_e2e
    """
    _scenario, _repo, _netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-001",
        _fully_modelled_constraints(),
    )
    client = _mount_operator_api(rebalance_service)

    solve_response = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
        headers={"Idempotency-Key": "idem-http-contract-solve"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert solve_response.status_code == 200, solve_response.text

    observed = _disclosure_contract(solve_response.json()["store"])
    expected = json.loads(DISCLOSURE_CONTRACT_FIXTURE.read_text(encoding="utf-8"))
    assert observed == expected, (
        "the Operator disclosure payload changed; the console is tested against "
        f"{DISCLOSURE_CONTRACT_FIXTURE.name}, so update that fixture and the UI "
        "test that reads it in the same change"
    )
    if engine is not None:
        engine.close()


def test_e2e_production_solve_over_http_to_operator_payload_and_durable_receipt(
    tmp_path: Path,
) -> None:
    """CP-SAT solve → FastAPI → the payload the console renders → durable receipt.

    The other success test in this module talks to `NetworkRebalanceService`
    directly, which leaves the HTTP boundary unverified: the response models are
    where the disclosure contract is actually declared, and a field the console
    reads could be dropped there without any service-level test noticing. This
    walks the same production solve through the shipped routes and then checks
    that the signature the last HTTP call produced exists as a sealed receipt in
    the NetPlan repository -- not as a field on the response that returned it.
    """
    scenario, repo, netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-001",
        _fully_modelled_constraints(),
        database_path=tmp_path / "netplan-disclosure-operator-e2e.sqlite3",
    )
    client = _mount_operator_api(rebalance_service)

    solve_response = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
        headers={"Idempotency-Key": "idem-http-solve", "X-Correlation-Id": "corr-http-solve"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert solve_response.status_code == 200, solve_response.text
    solved_store = solve_response.json()["store"]
    assert solved_store["status"] == "netplanreview"

    scenarios = solved_store["netPlanScenarios"]
    assert len(scenarios) >= 2, "the production solve must expose a primary and an alternative"
    primary = scenarios[0]

    # The six caps the production formulation can bind, and the two it
    # structurally cannot. Asserted over the wire because this partition is the
    # whole content of the disclosure: the console has no other source for it.
    assert set(primary["modelledConstraintClasses"]) == {
        "CAPITAL",
        "CONSTRUCTION",
        "EQUIPMENT",
        "LABOUR",
        "COVERAGE",
        "DILUTION",
    }
    assert set(primary["unmodelledConstraintClasses"]) == {"LEASE", "SEQUENCING"}
    assert primary["disclosureUndeclared"] is False
    assert primary["blockedConstraintClasses"] == []
    assert set(primary["acknowledgeableConstraintClasses"]) == {"LEASE", "SEQUENCING"}
    assert primary["disclosurePolicyVersionId"] == (
        default_netplan_disclosure_policy(tenant_id=TENANT_ID).policy_version_id
    )

    # Every alternative carries its own disclosure. An operator comparing plans
    # reads these rows side by side, and an alternative that arrived without a
    # classification would be the one that looked clean.
    for alternative in scenarios[1:]:
        assert alternative["disclosureUndeclared"] is False
        assert set(alternative["modelledConstraintClasses"]) | set(
            alternative["unmodelledConstraintClasses"]
        )

    select_response = client.post(
        f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{primary['id']}/select",
        headers={"Idempotency-Key": "idem-http-select", "X-Correlation-Id": "corr-http-select"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert select_response.status_code == 200, select_response.text
    assert select_response.json()["store"]["selectedScenarioId"] == primary["id"]

    # The management approval authority both services sign against. The
    # acknowledgement and the lifecycle transition below are both initiated by
    # the Operator HTTP submit boundary; there is no direct NetPlan submission
    # hiding behind this E2E.
    solve = repo.get_solve(scenario.scenario_id)
    assert solve is not None
    verifier = _attach_verifier(netplan_service, scenario, solve, receipt_id=RECEIPT_ID)
    rebalance_service.netplan_approval_verifier = verifier

    ack_reason = "租約條件已由商務處完成線下簽核；Q1-Q2 時序排程已與工程團隊確認。"
    submit_response = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
        headers={"Idempotency-Key": "idem-http-submit", "X-Correlation-Id": "corr-http-submit"},
        json={
            "actorRoleId": "expansionManager",
            "actorName": "王若寧",
            "reason": "Move scenario verified with CP-SAT and submitted for Govern review",
            "acknowledgedClasses": ["LEASE", "SEQUENCING"],
            "acknowledgementReason": ack_reason,
            "acknowledgementActorId": APPROVAL_PRINCIPAL,
            "approvalReceiptId": RECEIPT_ID,
        },
    )
    assert submit_response.status_code == 200, submit_response.text
    body = submit_response.json()
    assert body["store"]["status"] == "pendingapproval"
    assert repo.get_scenario(scenario.scenario_id).status.value == "pending_approval"

    approval = body["governApproval"]
    assert set(approval["acknowledgedConstraintClasses"]) == {"LEASE", "SEQUENCING"}
    assert approval["acknowledgementReason"] == ack_reason
    # Authority is the role the verified receipt carried, not the `actorRoleId`
    # this request supplied.
    assert approval["disclosureAcknowledgedByRole"] == AUTHORISED_ROLE
    assert approval["disclosureAcknowledgedBy"] == APPROVAL_PRINCIPAL
    assert approval["disclosureApprovalReceiptId"] == RECEIPT_ID
    assert approval["disclosureSolverProblemHash"] == solve.problem_hash

    # The durable half. The HTTP response naming an acknowledgement id is not
    # evidence that one was stored; this is.
    stored = repo.list_disclosure_acknowledgements(scenario.scenario_id)
    assert len(stored) == 1
    ack = stored[0]
    assert ack.acknowledgement_id == approval["disclosureAcknowledgementId"]
    assert ack.solver_problem_hash == solve.problem_hash
    assert ack.actor_role == AUTHORISED_ROLE
    assert ack.reason == ack_reason
    assert set(ack.acknowledged_classes) == {ConstraintClass.LEASE, ConstraintClass.SEQUENCING}
    assert ack.integrity_verified is True
    assert ack.receipt_hash == ack.compute_receipt_hash()

    decision = netplan_service.decide(
        scenario_id=scenario.scenario_id,
        decision="approved",
        reason="治理中心核准：六項硬限制經 CP-SAT 驗證，LEASE 與 SEQUENCING 由具權限角色具名簽核。",
        actor_id=APPROVAL_PRINCIPAL,
        approval_receipt_id=RECEIPT_ID,
        decided_at=MOMENT,
    )
    assert decision.decision == "approved"
    assert decision.disclosure_acknowledgement_id == ack.acknowledgement_id
    assert decision.authentic_approval_verified is True

    # The acknowledgement is durable across a new repository object, not merely
    # present in the service's process-local state.
    assert engine is not None
    engine.close()
    reopened_engine = SqliteEngine(tmp_path / "netplan-disclosure-operator-e2e.sqlite3")
    try:
        reopened_repo = DurableNetPlanRepository(SqliteDocumentStore(reopened_engine))
        reopened_ack = reopened_repo.list_disclosure_acknowledgements(scenario.scenario_id)
        assert len(reopened_ack) == 1
        assert reopened_ack[0].receipt_hash == reopened_ack[0].compute_receipt_hash()
        assert reopened_repo.get_scenario(scenario.scenario_id).status.value == "approved"
    finally:
        reopened_engine.close()


def test_e2e_selected_alternative_uses_one_approval_subject_end_to_end(
    tmp_path: Path,
) -> None:
    """An alternative row must keep its actions through acknowledgement and approval.

    Primary and alternative candidates share one solver problem hash. The
    selected candidate id, action signature, management receipt and durable
    ApprovalRecord therefore all have to agree, or a receipt for one row can be
    presented as approval for another.
    """
    scenario, repo, netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-ALTERNATIVE-001",
        _fully_modelled_constraints(),
        database_path=tmp_path / "netplan-disclosure-alternative-e2e.sqlite3",
    )
    assert engine is not None
    try:
        client = _mount_operator_api(rebalance_service)
        solved = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
            headers={"Idempotency-Key": "idem-http-alternative-solve"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert solved.status_code == 200, solved.text
        rows = solved.json()["store"]["netPlanScenarios"]
        assert len(rows) >= 2
        alternative = rows[1]

        selected = client.post(
            f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{alternative['id']}/select",
            headers={"Idempotency-Key": "idem-http-alternative-select"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert selected.status_code == 200, selected.text
        assert selected.json()["store"]["selectedScenarioId"] == alternative["id"]

        solve = repo.get_solve(scenario.scenario_id)
        assert solve is not None
        verifier = _attach_verifier(
            netplan_service,
            scenario,
            solve,
            receipt_id="receipt-e2e-alternative",
            selected_candidate_id=alternative["id"],
        )
        rebalance_service.netplan_approval_verifier = verifier

        acknowledgement_reason = "替代方案的租約與時序暴露已由具權限網路規劃主管確認。"
        submitted = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
            headers={"Idempotency-Key": "idem-http-alternative-submit"},
            json={
                "actorRoleId": "expansionManager",
                "actorName": "王若寧",
                "reason": "替代方案已由 Operator 提交 Govern 審核",
                "acknowledgedClasses": ["LEASE", "SEQUENCING"],
                "acknowledgementReason": acknowledgement_reason,
                "acknowledgementActorId": APPROVAL_PRINCIPAL,
                "approvalReceiptId": "receipt-e2e-alternative",
            },
        )
        assert submitted.status_code == 200, submitted.text
        body = submitted.json()
        approval_payload = body["governApproval"]
        assert body["store"]["selectedScenarioId"] == alternative["id"]
        assert approval_payload["selectedCandidateId"] == alternative["id"]
        assert approval_payload["selectedActions"] == alternative["actions"]

        stored_acknowledgements = repo.list_disclosure_acknowledgements(scenario.scenario_id)
        assert len(stored_acknowledgements) == 1
        acknowledgement = stored_acknowledgements[0]
        assert acknowledgement.selected_candidate_id == alternative["id"]
        assert approval_payload["disclosureAcknowledgementId"] == acknowledgement.acknowledgement_id
        assert approval_payload["disclosureBaselineContentHash"] == (
            acknowledgement.selected_baseline_content_hash
        )

        decision = netplan_service.decide(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="替代方案的 actions、disclosure 與管理簽核一致。",
            approval_receipt_id="receipt-e2e-alternative",
            decided_at=MOMENT,
        )
        assert decision.selected_candidate_id == alternative["id"]
        assert decision.selected_action_signature == tuple(
            sorted(
                (action["entity_id"], action["action"])
                for action in alternative["actions"]
            )
        )
        assert decision.selected_baseline_content_hash == (
            acknowledgement.selected_baseline_content_hash
        )
        assert decision.authentic_approval_verified is True

        execution = netplan_service.execute(
            scenario.scenario_id,
            executed_by="alternative-executor",
            executed_at=MOMENT,
        )
        assert tuple(
            sorted((action.entity_id, action.action.value) for action in execution.actions)
        ) == decision.selected_action_signature
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("period_keys", "candidate_index", "early_exit"),
    [
        (periods, index, False)
        for periods in (("",), ("2026Q3",), ("2026Q3", "2026Q4"))
        for index in (0, 1)
    ] + [(("2026Q3", "2026Q4"), 0, True)],
)
@pytest.mark.parametrize("tamper_period", [False, True], ids=["intact", "tampered-period"])
def test_e2e_period_bound_candidate_disclosure_over_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    period_keys: tuple[str, ...],
    candidate_index: int,
    early_exit: bool,
    tamper_period: bool,
) -> None:
    """The CP-SAT candidate, console plan and durable approval bind the same periods.

    Repeated STORE-101 actions used to produce period-qualified NetPlan receipts
    but unqualified OpsBoard signatures, rejecting an otherwise valid submit.
    Single-period receipts must retain their legacy unqualified spelling.
    """
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    constraints = _fully_modelled_constraints(
        min_coverage_delta=0.0,
        enforce_multiperiod_sequencing=len(period_keys) > 1,
    )
    if early_exit:
        constraints = replace(
            constraints, min_action_counts={NetworkAction.EXIT: 1},
            max_action_counts={NetworkAction.KEEP: 0, NetworkAction.IMPROVE: 0, NetworkAction.MOVE: 0},
        )
    scenario = replace(
        _build_scenario(scenario_id="SCENARIO-E2E-PERIODS", constraints=constraints),
        planning_horizon="2026-07-01..2026-12-31",
        options_by_entity={
            "STORE-101": tuple(
                replace(option, period_key=period)
                for period in period_keys
                for option in (
                    (replace(_options()["STORE-101"][0], action=NetworkAction.EXIT),)
                    if early_exit else _options()["STORE-101"]
                )
            )
        },
    )
    scenario, repo, netplan_service, rebalance_service, engine = _canonical_surface(
        scenario.scenario_id,
        constraints,
        scenario=scenario,
        database_path=tmp_path / "netplan-period-disclosure.sqlite3",
    )
    assert engine is not None
    try:
        client = _mount_operator_api(rebalance_service)
        solved = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
            headers={"Idempotency-Key": "idem-period-solve"},
            json={"actorRoleId": "expansionManager"},
        )
        assert solved.status_code == 200, solved.text
        solve = repo.get_solve(scenario.scenario_id)
        assert solve is not None
        assert solve.result.solver_version == "netplan-ortools-cp-sat-v3"
        row = solved.json()["store"]["netPlanScenarios"][candidate_index]
        assert row["disclosureUndeclared"] is False
        selected_periods = period_keys[:1] if early_exit else period_keys
        assert len(row["actions"]) == len(selected_periods)
        assert {action["entity_id"] for action in row["actions"]} == {"STORE-101"}
        assert {action["period_key"] for action in row["actions"]} == set(selected_periods)
        expected_signature = sorted(
            [
                f"STORE-101@{action['period_key']}" if len(period_keys) > 1 else "STORE-101",
                action["action"],
            ]
            for action in row["actions"]
        )
        selected = client.post(
            f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{row['id']}/select",
            headers={"Idempotency-Key": "idem-period-select"},
            json={"actorRoleId": "expansionManager"},
        )
        assert selected.status_code == 200, selected.text
        rebalance_service.netplan_approval_verifier = _attach_verifier(
            netplan_service, scenario, solve, selected_candidate_id=row["id"],
        )
        if tamper_period:
            projection = rebalance_service._scenario(rebalance_service._store("STORE-101"), row["id"])
            # Keep candidate id, action types, economics and disclosure intact.
            projection["actions"][0]["period_key"] = "2027Q1"

        submitted = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
            headers={"Idempotency-Key": "idem-period-submit"},
            json={
                "actorRoleId": "expansionManager",
                "reason": "Submit the selected period-bound candidate for Govern review",
                "acknowledgedClasses": row["acknowledgeableConstraintClasses"],
                "acknowledgementReason": "Unmodelled lease and scheduling exposure accepted by authority",
                "acknowledgementActorId": APPROVAL_PRINCIPAL,
                "approvalReceiptId": RECEIPT_ID,
            },
        )
        if tamper_period:
            assert submitted.status_code == 422, submitted.text
            assert "actions do not match the canonical candidate" in submitted.text
            assert repo.list_disclosure_acknowledgements(scenario.scenario_id) == []
            assert repo.get_scenario(scenario.scenario_id).status is NetPlanScenarioStatus.SOLVED
            store = rebalance_service._store("STORE-101")
            assert store["status"] == "netplanreview"
            assert not store.get("relatedApprovalId")
            snapshot = client.get("/api/v1/operator/network-rebalance")
            assert snapshot.status_code == 200, snapshot.text
            projected = next(
                item for item in snapshot.json()["stores"][0]["netPlanScenarios"]
                if item["id"] == row["id"]
            )
            assert projected["disclosureUndeclared"] is True
            assert projected["modelledConstraintClasses"] == []
            return

        assert submitted.status_code == 200, submitted.text
        approval = submitted.json()["governApproval"]
        assert approval["selectedCandidateId"] == row["id"]
        assert approval["selectedActions"] == row["actions"]
        assert approval["selectedActionSignature"] == expected_signature
        assert approval["disclosureAcknowledgedByRole"] == AUTHORISED_ROLE
        assert approval["disclosureAcknowledgedBy"] == APPROVAL_PRINCIPAL
        assert approval["disclosureApprovalReceiptId"] == RECEIPT_ID
        acknowledgements = repo.list_disclosure_acknowledgements(scenario.scenario_id)
        assert len(acknowledgements) == 1
        acknowledgement = acknowledgements[0]
        assert acknowledgement.selected_candidate_id == row["id"]
        assert [list(item) for item in acknowledgement.selected_action_signature] == expected_signature
        assert acknowledgement.solver_problem_hash == solve.problem_hash
        assert approval["disclosureSolverProblemHash"] == solve.problem_hash
        assert approval["disclosureBaselineContentHash"] == acknowledgement.selected_baseline_content_hash
        assert approval["disclosureAcknowledgementId"] == acknowledgement.acknowledgement_id
        assert acknowledgement.integrity_verified is True
        assert acknowledgement.receipt_hash == acknowledgement.compute_receipt_hash()
        if early_exit:
            # EXIT still crosses the real high-risk operation gate. Enable only
            # this isolated database's owner through the signed test-admin API;
            # do not mock the gate or mutate a global registry.
            from tests.integration._operation_flag_fixtures import (
                NETPLAN_MOVE_EXIT_FLAG,
                enable_operation_flag,
                new_operation_flags,
            )

            flags, queue = new_operation_flags(engine)
            enable_operation_flag(flags, key=NETPLAN_MOVE_EXIT_FLAG, tenant_id=TENANT_ID, queue=queue)
            netplan_service.feature_flags = flags
            netplan_service.job_queue = queue
        decision = netplan_service.decide(
            scenario.scenario_id,
            actor_id=APPROVAL_PRINCIPAL,
            reason="Approve the same candidate and periods as the disclosure receipt",
            approval_receipt_id=RECEIPT_ID,
            decided_at=MOMENT,
        )
        assert decision.authentic_approval_verified is True
        assert decision.selected_candidate_id == row["id"]
        assert [list(item) for item in decision.selected_action_signature] == expected_signature
        assert decision.selected_baseline_content_hash == acknowledgement.selected_baseline_content_hash
        assert decision.disclosure_acknowledgement_id == acknowledgement.acknowledgement_id
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("tamper_label", "tamper"),
    [
        # The reported fail-open: the row keeps its candidate id and its full
        # eight-class partition, and claims the alternative selects nothing.
        ("emptied actions", lambda row: row.update({"actions": []})),
        # Same moves, restated economics. The signature survives, so a check
        # built only on (entity, action) pairs would pass this.
        (
            "restated action margin",
            lambda row: row["actions"][0].update(
                {"expected_gross_margin": row["actions"][0]["expected_gross_margin"] + 500_000.0}
            ),
        ),
        # One extra move appended: the plan the operator reads is larger than
        # the plan the NetPlan receipt is bound to.
        (
            "appended action",
            lambda row: row["actions"].append(
                {
                    "entity_id": "CAND-ZZZ",
                    "action": "OPEN",
                    "expected_gross_margin": 9_000_000.0,
                    "budget_cost": 0.0,
                    "risk_score": 0.1,
                    "capacity_delta": 40,
                    "construction_days": None,
                    "equipment_units": None,
                    "labour_headcount": None,
                    "coverage_delta": None,
                    "dilution_zone_id": "",
                    "period_key": "",
                    "source_snapshot_ids": [],
                    "notes": [],
                }
            ),
        ),
        # The aggregate impact figures the console renders beside the actions.
        ("restated score", lambda row: row.update({"score": row["score"] + 1_000_000.0})),
        (
            "restated investment",
            lambda row: row.update({"investmentTwd": row["investmentTwd"] / 2}),
        ),
        (
            "restated binding constraints",
            lambda row: row.update({"bindingConstraints": ["max_budget"]}),
        ),
        # The approval title and the evidence trail are copied off the row, so
        # a rename or a rewritten evidence list mislabels the record an
        # approver reads and re-derives the decision from.
        ("renamed row", lambda row: row.update({"name": "NetPlan primary plan"})),
        ("rewritten evidence", lambda row: row.update({"evidenceIds": ["EV-FORGED"]})),
    ],
)
def test_e2e_tampered_projection_row_cannot_reach_govern_or_a_durable_receipt(
    tmp_path: Path,
    tamper_label: str,
    tamper: Any,
) -> None:
    """A projection edit that keeps the row's identity must not reach approval.

    The candidate id and the disclosure partition say *which* canonical plan a
    row claims to be; they survive untouched when the row's plan content is
    rewritten. The durable NetPlan acknowledgement and ApprovalRecord are bound
    to the canonical candidate's actions, so a submit gate that reconciles only
    the identifiers publishes a Govern approval describing one plan while the
    NetPlan record describes another, under a single candidate id.

    Every case here leaves the eight-class partition and the candidate id
    exactly as the solver produced them.
    """
    scenario, repo, netplan_service, rebalance_service, engine = _canonical_surface(
        f"SCENARIO-E2E-TAMPER-{tamper_label.replace(' ', '-').upper()}",
        _fully_modelled_constraints(),
        database_path=tmp_path / "netplan-disclosure-tamper-e2e.sqlite3",
    )
    assert engine is not None
    try:
        client = _mount_operator_api(rebalance_service)
        solved = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
            headers={"Idempotency-Key": "idem-tamper-solve"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert solved.status_code == 200, solved.text
        rows = solved.json()["store"]["netPlanScenarios"]
        assert len(rows) >= 2
        alternative_id = rows[1]["id"]

        selected = client.post(
            f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{alternative_id}/select",
            headers={"Idempotency-Key": "idem-tamper-select"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert selected.status_code == 200, selected.text

        solve = repo.get_solve(scenario.scenario_id)
        assert solve is not None
        verifier = _attach_verifier(
            netplan_service,
            scenario,
            solve,
            receipt_id="receipt-e2e-tamper",
            selected_candidate_id=alternative_id,
        )
        rebalance_service.netplan_approval_verifier = verifier

        store = rebalance_service._store("STORE-101")
        row = next(
            item for item in store["netPlanScenarios"] if item["id"] == alternative_id
        )
        untouched_partition = (
            list(row["modelledConstraintClasses"]),
            list(row["unmodelledConstraintClasses"]),
        )
        tamper(row)
        assert row["id"] == alternative_id, "the tamper must not change the row identity"
        assert (
            list(row["modelledConstraintClasses"]),
            list(row["unmodelledConstraintClasses"]),
        ) == untouched_partition, "the tamper must not change the disclosure partition"

        submitted = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
            headers={"Idempotency-Key": f"idem-tamper-submit-{tamper_label}"},
            json={
                "actorRoleId": "expansionManager",
                "actorName": "王若寧",
                "reason": "替代方案已由 Operator 提交 Govern 審核",
                "acknowledgedClasses": ["LEASE", "SEQUENCING"],
                "acknowledgementReason": "替代方案的租約與時序暴露已由具權限網路規劃主管確認。",
                "acknowledgementActorId": APPROVAL_PRINCIPAL,
                "approvalReceiptId": "receipt-e2e-tamper",
            },
        )
        assert submitted.status_code == 422, submitted.text

        # Nothing partial may survive the refusal: no Govern approval, no
        # durable signature, and the canonical scenario still SOLVED so a later
        # decide cannot find something to approve.
        assert repo.list_disclosure_acknowledgements(scenario.scenario_id) == []
        assert repo.get_scenario(scenario.scenario_id).status.value == "solved"

        snapshot = client.get("/api/v1/operator/network-rebalance")
        assert snapshot.status_code == 200, snapshot.text
        store_payload = next(
            item for item in snapshot.json()["stores"] if item["storeId"] == "STORE-101"
        )
        assert store_payload["status"] == "netplanreview"
        assert not store_payload.get("relatedApprovalId")
        # The console must not present the tampered row as verified either: a
        # row that cannot be reconciled is unverifiable, not fully modelled.
        tampered_view = next(
            item
            for item in store_payload["netPlanScenarios"]
            if item["id"] == alternative_id
        )
        assert tampered_view["disclosureUndeclared"] is True
        assert tampered_view["modelledConstraintClasses"] == []
    finally:
        engine.close()


def test_e2e_untampered_alternative_approval_quotes_the_canonical_actions(
    tmp_path: Path,
) -> None:
    """The Govern approval carries the canonical candidate's actions and signature.

    The companion to the tamper cases above: the reconciliation is only
    meaningful if the approval that survives it is provably derived from the
    canonical solve rather than copied from the row it was reconciled against.
    """
    scenario, repo, netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-CANONICAL-QUOTE-001",
        _fully_modelled_constraints(),
        database_path=tmp_path / "netplan-disclosure-canonical-quote.sqlite3",
    )
    assert engine is not None
    try:
        client = _mount_operator_api(rebalance_service)
        solved = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
            headers={"Idempotency-Key": "idem-quote-solve"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert solved.status_code == 200, solved.text
        alternative = solved.json()["store"]["netPlanScenarios"][1]

        selected = client.post(
            f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{alternative['id']}/select",
            headers={"Idempotency-Key": "idem-quote-select"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert selected.status_code == 200, selected.text

        solve = repo.get_solve(scenario.scenario_id)
        assert solve is not None
        index = int(alternative["id"].rsplit(":", 1)[1]) - 1
        canonical_actions = solve.result.alternatives[index].actions
        rebalance_service.netplan_approval_verifier = _attach_verifier(
            netplan_service,
            scenario,
            solve,
            receipt_id="receipt-e2e-quote",
            selected_candidate_id=alternative["id"],
        )

        submitted = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
            headers={"Idempotency-Key": "idem-quote-submit"},
            json={
                "actorRoleId": "expansionManager",
                "actorName": "王若寧",
                "reason": "替代方案已由 Operator 提交 Govern 審核",
                "acknowledgedClasses": ["LEASE", "SEQUENCING"],
                "acknowledgementReason": "替代方案的租約與時序暴露已由具權限網路規劃主管確認。",
                "acknowledgementActorId": APPROVAL_PRINCIPAL,
                "approvalReceiptId": "receipt-e2e-quote",
            },
        )
        assert submitted.status_code == 200, submitted.text
        approval = submitted.json()["governApproval"]
        assert approval["selectedActions"] == [
            action.to_dict() for action in canonical_actions
        ]
        expected_signature = sorted(
            [action.entity_id, action.action.value] for action in canonical_actions
        )
        assert approval["selectedActionSignature"] == expected_signature

        acknowledgement = repo.list_disclosure_acknowledgements(scenario.scenario_id)[0]
        assert [
            list(item) for item in acknowledgement.selected_action_signature
        ] == expected_signature
        assert acknowledgement.solver_problem_hash == solve.problem_hash
    finally:
        engine.close()


def test_e2e_undisclosed_scenario_is_refused_over_http_and_reported_undeclared() -> None:
    """The HTTP boundary reports and refuses a doubly-empty disclosure.

    Both halves matter and they are the same fact: the snapshot the console
    fetches has to mark the scenario unverifiable, and the submit route has to
    refuse it. A surface that only did the first would be relying on the console
    to enforce a governance rule.
    """
    scenario, _repo, _netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-UNDISCLOSED-001",
        _fully_modelled_constraints(),
    )
    client = _mount_operator_api(rebalance_service)

    solve_response = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
        headers={"Idempotency-Key": "idem-http-undisclosed-solve"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert solve_response.status_code == 200, solve_response.text
    scenario_id = solve_response.json()["store"]["netPlanScenarios"][0]["id"]

    select_response = client.post(
        f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{scenario_id}/select",
        headers={"Idempotency-Key": "idem-http-undisclosed-select"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    assert select_response.status_code == 200, select_response.text

    # Strip the disclosure the solve produced, leaving both halves present and
    # empty -- the shape a solver that reported nothing would send.
    for row in rebalance_service._store("STORE-101")["netPlanScenarios"]:
        for key in (
            "modelledConstraintClasses",
            "modelled_constraint_classes",
            "unmodelledConstraintClasses",
            "unmodelled_constraint_classes",
        ):
            row[key] = []

    snapshot = client.get(
        "/api/v1/operator/network-rebalance?selectedStoreId=STORE-101",
    )
    assert snapshot.status_code == 200, snapshot.text
    projected = snapshot.json()["stores"][0]["netPlanScenarios"]
    assert projected
    for row in projected:
        assert row["disclosureUndeclared"] is True, row["id"]
        assert row["blockedConstraintClasses"] == []
        assert row["acknowledgeableConstraintClasses"] == []

    refused = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
        headers={"Idempotency-Key": "idem-http-undisclosed-submit"},
        json={
            "actorRoleId": "expansionManager",
            "actorName": "王若寧",
            "reason": "submit an undisclosed plan over HTTP",
        },
    )
    assert refused.status_code == 422, refused.text
    assert "neither modelled nor unmodelled" in refused.json()["detail"]
    assert rebalance_service._state["governApprovals"] == []
    assert (
        client.get("/api/v1/operator/network-rebalance").json()["stores"][0]["status"]
        == "netplanreview"
    )
    if engine is not None:
        engine.close()


# --------------------------------------------------------------------------
# Partial disclosures on the legacy / fixture-mode submit and read paths.
#
# The canonical path reconciles every row against the durable solve, so a
# tampered subset there is caught by the reconciliation. The fixture-mode path
# has no canonical solve to compare against and read the two lists at face
# value -- and, until this, only refused the row that named *nothing*. A row
# saying `modelled=[CAPITAL], unmodelled=[]` was accepted as a plan with no
# outstanding exposure, so the policy found nothing to block, nothing to have
# signed, and opened a Govern approval on a solve that had answered one of the
# eight questions ODP-FR-NET-002 asks.
# --------------------------------------------------------------------------

_PARTITION_DEFECTS = (
    pytest.param(
        ["CAPITAL"],
        [],
        "omits required constraint classes",
        id="silent about seven of the eight classes",
    ),
    pytest.param(
        ["CAPITAL", "LEASE"],
        [
            "LEASE",
            "CONSTRUCTION",
            "EQUIPMENT",
            "LABOUR",
            "COVERAGE",
            "DILUTION",
            "SEQUENCING",
        ],
        "overlap between modelled and unmodelled",
        id="one class claimed as both bound and unbound",
    ),
    pytest.param(
        ["CAPITAL", "CAPITAL"],
        [
            "LEASE",
            "CONSTRUCTION",
            "EQUIPMENT",
            "LABOUR",
            "COVERAGE",
            "DILUTION",
            "SEQUENCING",
        ],
        "repeats constraint class",
        id="one class named twice",
    ),
    pytest.param(
        ["CAPITAL", "WEATHER"],
        [
            "LEASE",
            "CONSTRUCTION",
            "EQUIPMENT",
            "LABOUR",
            "COVERAGE",
            "DILUTION",
            "SEQUENCING",
        ],
        "unknown constraint class",
        id="a class the requirement does not define",
    ),
)


def _rebalance_service_with_disclosure(
    modelled: list[str], unmodelled: list[str]
) -> NetworkRebalanceService:
    """A fixture-mode Operator surface carrying one hand-written disclosure."""
    policy_repo = InMemoryDecisionPolicyRepository(
        [default_netplan_disclosure_policy(tenant_id=TENANT_ID)]
    )
    service = NetworkRebalanceService(
        netplan_policy_repository=policy_repo,
        tenant_id=TENANT_ID,
    )

    def _actor(step: str) -> dict[str, str]:
        return {
            "actor_role_id": "expansionManager",
            "actor_name": "王若寧",
            "idempotency_key": f"idem-partition-{step}",
            "correlation_id": f"corr-partition-{step}",
        }

    service.request_avm(store_id="RB-801", **_actor("avm-request"))
    service.complete_avm(store_id="RB-801", **_actor("avm-complete"))
    service.solve_netplan(store_id="RB-801", **_actor("solve"))
    service.select_scenario(store_id="RB-801", scenario_id="move", **_actor("select"))

    store = service._store("RB-801")
    for scenario in store["netPlanScenarios"]:
        scenario["modelledConstraintClasses"] = list(modelled)
        scenario["modelled_constraint_classes"] = list(modelled)
        scenario["unmodelledConstraintClasses"] = list(unmodelled)
        scenario["unmodelled_constraint_classes"] = list(unmodelled)
    return service


@pytest.mark.parametrize(("modelled", "unmodelled", "expected"), _PARTITION_DEFECTS)
def test_e2e_incomplete_partition_is_refused_at_the_operator_submit_boundary(
    modelled: list[str], unmodelled: list[str], expected: str
) -> None:
    """Anything short of a whole partition refuses, and creates no approval.

    The four cases are one rule seen four ways: a disclosure is a statement
    about all eight classes, so a missing class, a class on both sides, a
    repeat and an unknown name are all the same failure -- the row does not say
    what this solve was verified against. Reading any of them as "no exposure"
    is the inference that turns an unanswered question into a clean bill of
    health.
    """
    service = _rebalance_service_with_disclosure(modelled, unmodelled)

    with pytest.raises(NetworkRebalancePolicyError) as exc:
        service.submit_review(
            store_id="RB-801",
            reason="submit a plan whose disclosure is not a partition",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-partition-submit",
            correlation_id="corr-partition-submit",
        )
    assert expected in str(exc.value)
    # The refusal has to be the absence of an approval, not an approval with a
    # note attached. Govern reads this list.
    assert service._state["governApprovals"] == []
    assert service.snapshot(selected_store_id="RB-801")["stores"][0]["status"] == (
        "netplanreview"
    )


@pytest.mark.parametrize(
    ("modelled", "unmodelled"),
    [pytest.param(case.values[0], case.values[1], id=case.id) for case in _PARTITION_DEFECTS],
)
def test_e2e_incomplete_partition_reads_as_undeclared_and_projects_no_classes(
    modelled: list[str], unmodelled: list[str]
) -> None:
    """The read path agrees with the gate, and echoes back none of the subset.

    Two claims. The snapshot must mark the row unverifiable, because a console
    that classified it more generously than the gate would draw a live submit
    button over a plan the server rejects. And it must project *empty* class
    lists: echoing `modelled=[CAPITAL]` from a row the server just refused to
    believe hands the console a verification claim about CAPITAL that nothing
    established -- which is what the console then rendered as a badge.
    """
    service = _rebalance_service_with_disclosure(modelled, unmodelled)

    row = service.snapshot(selected_store_id="RB-801")["stores"][0]["netPlanScenarios"][0]
    assert row["disclosureUndeclared"] is True
    assert row["modelledConstraintClasses"] == []
    assert row["unmodelledConstraintClasses"] == []
    assert row["modelled_constraint_classes"] == []
    assert row["unmodelled_constraint_classes"] == []
    assert row["blockedConstraintClasses"] == []
    assert row["acknowledgeableConstraintClasses"] == []
    assert row["disclosurePolicyVersionId"] is None


def test_e2e_incomplete_partition_cannot_be_repaired_by_naming_acknowledgements() -> None:
    """A signature does not supply a disclosure the solve never made.

    The acknowledgement path is the one route by which an unmodelled class
    reaches Govern, so it is worth checking against a plan that never said which
    classes those are. The classes named here are exactly the two the policy
    permits waiving -- the submission that would have looked most legitimate.
    """
    service = _rebalance_service_with_disclosure(["CAPITAL"], [])

    with pytest.raises(NetworkRebalancePolicyError) as exc:
        service.submit_review(
            store_id="RB-801",
            reason="submit a partial disclosure with a signature attached",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-partition-ack",
            correlation_id="corr-partition-ack",
            acknowledged_classes=["LEASE", "SEQUENCING"],
            acknowledgement_reason="租約與時序風險由商務處承擔",
            acknowledgement_actor_id=APPROVAL_PRINCIPAL,
            approval_receipt_id=RECEIPT_ID,
        )
    assert "omits required constraint classes" in str(exc.value)
    assert service._state["governApprovals"] == []


def test_e2e_partial_disclosure_is_refused_over_http_and_reported_undeclared() -> None:
    """The same rule at the HTTP boundary the console actually talks to."""
    _scenario, _repo, _netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-PARTIAL-001",
        _fully_modelled_constraints(),
    )
    try:
        client = _mount_operator_api(rebalance_service)
        solve_response = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
            headers={"Idempotency-Key": "idem-http-partial-solve"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert solve_response.status_code == 200, solve_response.text
        scenario_id = solve_response.json()["store"]["netPlanScenarios"][0]["id"]

        select_response = client.post(
            f"/api/v1/operator/network-rebalance/stores/STORE-101/scenarios/{scenario_id}/select",
            headers={"Idempotency-Key": "idem-http-partial-select"},
            json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
        )
        assert select_response.status_code == 200, select_response.text

        # Not the doubly-empty shape that was already refused: one class named,
        # seven unmentioned, which is what an empty unmodelled list next to a
        # populated modelled list amounts to.
        for row in rebalance_service._store("STORE-101")["netPlanScenarios"]:
            row["modelledConstraintClasses"] = ["CAPITAL"]
            row["modelled_constraint_classes"] = ["CAPITAL"]
            row["unmodelledConstraintClasses"] = []
            row["unmodelled_constraint_classes"] = []

        snapshot = client.get(
            "/api/v1/operator/network-rebalance?selectedStoreId=STORE-101",
        )
        assert snapshot.status_code == 200, snapshot.text
        for row in snapshot.json()["stores"][0]["netPlanScenarios"]:
            assert row["disclosureUndeclared"] is True, row["id"]
            assert row["modelledConstraintClasses"] == []
            assert row["unmodelledConstraintClasses"] == []

        refused = client.post(
            "/api/v1/operator/network-rebalance/stores/STORE-101/submit-review",
            headers={"Idempotency-Key": "idem-http-partial-submit"},
            json={
                "actorRoleId": "expansionManager",
                "actorName": "王若寧",
                "reason": "submit a partial disclosure over HTTP",
            },
        )
        assert refused.status_code == 422, refused.text
        assert rebalance_service._state["governApprovals"] == []
        assert (
            client.get("/api/v1/operator/network-rebalance").json()["stores"][0]["status"]
            == "netplanreview"
        )
    finally:
        if engine is not None:
            engine.close()


# --------------------------------------------------------------------------
# Submission atomicity.
#
# One submission is three writes in two stores: the NetPlan lifecycle advances
# to PENDING_APPROVAL, the disclosure receipt becomes durable, and Govern gains
# an approval. Performed as three independent calls, a failure in the second or
# third left the first standing -- a signature with no submission behind it, or
# a scenario stranded in PENDING_APPROVAL that the Operator surface could never
# retry, because the retry demands a SOLVED scenario.
# --------------------------------------------------------------------------


class _FailingAcknowledgementRepository:
    """A NetPlan repository that refuses exactly one write.

    Wrapping rather than subclassing, because what is being tested is the
    caller's behaviour when a durable write fails -- not any particular
    repository's. Every other call is delegated untouched, so the scenario, the
    solve and the receipts are the real ones.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.attempted_acknowledgements = 0

    def save_disclosure_acknowledgement(self, acknowledgement: Any) -> Any:
        self.attempted_acknowledgements += 1
        raise RuntimeError("durable acknowledgement store is unavailable")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _submitted_canonical_surface(
    scenario_id: str,
    *,
    govern_approval_writer: Any | None = None,
) -> tuple[NetPlanScenario, Any, NetPlanService, NetworkRebalanceService]:
    """A canonical surface solved and selected, one `submit_review` from Govern."""
    scenario, repo, service, rebalance_service, _engine = _canonical_surface(
        scenario_id,
        _fully_modelled_constraints(),
    )
    rebalance_service._govern_approval_writer = govern_approval_writer
    rebalance_service.solve_netplan(
        store_id="STORE-101",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key=f"idem-{scenario_id}-solve",
        correlation_id=f"corr-{scenario_id}-solve",
    )
    rebalance_service.select_scenario(
        store_id="STORE-101",
        scenario_id=scenario.scenario_id,
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key=f"idem-{scenario_id}-select",
        correlation_id=f"corr-{scenario_id}-select",
    )
    solve = repo.get_solve(scenario.scenario_id)
    assert solve is not None
    rebalance_service.netplan_approval_verifier = _attach_verifier(
        service, scenario, solve, receipt_id=RECEIPT_ID
    )
    return scenario, repo, service, rebalance_service


_ACK_SUBMISSION = {
    "acknowledged_classes": ["LEASE", "SEQUENCING"],
    "acknowledgement_reason": "租約與時序風險已由授權主管線下承擔並記錄。",
    "acknowledgement_actor_id": APPROVAL_PRINCIPAL,
    "approval_receipt_id": RECEIPT_ID,
}


def test_e2e_failed_govern_write_leaves_no_half_submitted_lifecycle() -> None:
    """A Govern write that fails rolls the NetPlan lifecycle back.

    The Govern writer is an opaque callable into another bounded context, so
    this service cannot reverse it -- which is exactly why it goes last, and why
    everything before it has to be reversible. Without the rollback the scenario
    sat in PENDING_APPROVAL with no Govern approval to act on it, and the
    Operator retry could never succeed: `submit_review` requires a SOLVED
    canonical scenario, so the store was stuck for good.
    """

    def _refuse(approval: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("govern approval store is unavailable")

    scenario, repo, service, rebalance_service = _submitted_canonical_surface(
        "SCENARIO-E2E-ATOMIC-GOVERN-001",
        govern_approval_writer=_refuse,
    )

    with pytest.raises(RuntimeError, match="govern approval store is unavailable"):
        rebalance_service.submit_review(
            store_id="STORE-101",
            reason="submit while Govern is unavailable",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-atomic-govern-submit",
            correlation_id="corr-atomic-govern-submit",
            **_ACK_SUBMISSION,
        )

    # The lifecycle is back where it started, so the operator can retry.
    persisted = repo.get_scenario(scenario.scenario_id)
    assert persisted.status is NetPlanScenarioStatus.SOLVED
    # No transition was left in the history either: the compensation restores
    # the scenario, it does not append a second event describing the first.
    assert all(
        entry.to_status is not NetPlanScenarioStatus.PENDING_APPROVAL
        for entry in persisted.status_history
    )
    assert rebalance_service._state["governApprovals"] == []
    assert rebalance_service._store("STORE-101")["status"] == "netplanreview"
    assert rebalance_service._store("STORE-101").get("relatedApprovalId") is None

    # A receipt is immutable once written -- deleting signatures to tidy up
    # would be a worse property than the one it bought -- so the sealed receipt
    # survives. What matters is that it authorises nothing: an approval needs a
    # scenario in PENDING_APPROVAL, and the compensation put it back to SOLVED.
    with pytest.raises(InvalidNetPlanTransitionError):
        service.decide(
            scenario_id=scenario.scenario_id,
            decision="approved",
            reason="approve on the strength of an orphaned receipt",
            actor_id=APPROVAL_PRINCIPAL,
            approval_receipt_id=RECEIPT_ID,
            decided_at=MOMENT,
        )


def test_e2e_failed_receipt_write_leaves_neither_receipt_nor_lifecycle() -> None:
    """A receipt that cannot be stored takes the whole submission with it.

    This is the fully atomic case: the only durable effect that had landed is
    the lifecycle transition, and it is reversible, so a refusal here leaves the
    system byte-for-byte where it was. No approval reaches Govern citing a
    receipt that does not exist.
    """
    scenario, repo, _service, rebalance_service = _submitted_canonical_surface(
        "SCENARIO-E2E-ATOMIC-RECEIPT-001",
        govern_approval_writer=None,
    )
    written_approvals: list[dict[str, Any]] = []
    rebalance_service._govern_approval_writer = lambda approval: (
        written_approvals.append(approval) or approval
    )
    failing = _FailingAcknowledgementRepository(repo)
    rebalance_service._netplan_repository = failing

    with pytest.raises(RuntimeError, match="durable acknowledgement store is unavailable"):
        rebalance_service.submit_review(
            store_id="STORE-101",
            reason="submit while the receipt store is unavailable",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-atomic-receipt-submit",
            correlation_id="corr-atomic-receipt-submit",
            **_ACK_SUBMISSION,
        )

    assert failing.attempted_acknowledgements == 1
    assert repo.list_disclosure_acknowledgements(scenario.scenario_id) == []
    assert repo.get_scenario(scenario.scenario_id).status is NetPlanScenarioStatus.SOLVED
    # The Govern writer is sequenced after the receipt, so it was never reached.
    # An approval naming a receipt that does not exist is the shape this
    # ordering exists to make impossible.
    assert written_approvals == []
    assert rebalance_service._state["governApprovals"] == []
    assert rebalance_service._store("STORE-101")["status"] == "netplanreview"


def test_e2e_submission_retries_cleanly_after_a_failed_govern_write() -> None:
    """The rollback is not just tidy, it is what makes the retry work.

    A partial submission that left the canonical scenario in PENDING_APPROVAL
    was unrecoverable through the product: `submit_review` reconciles the row
    against a canonical solve it requires to be SOLVED, so every retry refused
    with a message about lifecycle state rather than about the Govern outage
    that actually happened.
    """
    attempts: list[dict[str, Any]] = []

    def _fail_once(approval: dict[str, Any]) -> dict[str, Any]:
        attempts.append(approval)
        if len(attempts) == 1:
            raise RuntimeError("govern approval store is unavailable")
        return approval

    scenario, repo, service, rebalance_service = _submitted_canonical_surface(
        "SCENARIO-E2E-ATOMIC-RETRY-001",
        govern_approval_writer=_fail_once,
    )

    with pytest.raises(RuntimeError):
        rebalance_service.submit_review(
            store_id="STORE-101",
            reason="first submission, Govern unavailable",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-atomic-retry-first",
            correlation_id="corr-atomic-retry-first",
            **_ACK_SUBMISSION,
        )

    result = rebalance_service.submit_review(
        store_id="STORE-101",
        reason="second submission, Govern recovered",
        actor_role_id="expansionManager",
        actor_name="王若寧",
        idempotency_key="idem-atomic-retry-second",
        correlation_id="corr-atomic-retry-second",
        **_ACK_SUBMISSION,
    )

    assert result["store"]["status"] == "pendingapproval"
    approval = result["governApproval"]
    assert repo.get_scenario(scenario.scenario_id).status is (
        NetPlanScenarioStatus.PENDING_APPROVAL
    )

    # The approval names the receipt the successful attempt wrote, not the one
    # the failed attempt left behind. `_find_valid_acknowledgement` takes the
    # most recent signature covering this solve, so the decision and the
    # approval have to agree about which one that is.
    stored = repo.list_disclosure_acknowledgements(scenario.scenario_id)
    assert len(stored) == 2, "the first attempt's sealed receipt is immutable, not deleted"
    newest = max(stored, key=lambda item: item.acknowledged_at)
    assert approval["disclosureAcknowledgementId"] == newest.acknowledgement_id

    decided = service.decide(
        scenario_id=scenario.scenario_id,
        decision="approved",
        reason="治理中心核准：未建模之 LEASE 與 SEQUENCING 已由授權主管具名簽核。",
        actor_id=APPROVAL_PRINCIPAL,
        approval_receipt_id=RECEIPT_ID,
        decided_at=MOMENT,
    )
    assert decided.decision == "approved"
    assert decided.disclosure_acknowledgement_id == newest.acknowledgement_id


def _write_disclosure_contract_fixture() -> None:
    """Rewrite the fixture from a live solve.

    A script rather than a test-time side effect. A test that repaired the file
    it checks would report agreement between the console and an API contract
    that had just changed underneath it, which is the one thing this fixture
    exists to make impossible.
    """
    _scenario, _repo, _netplan_service, rebalance_service, engine = _canonical_surface(
        "SCENARIO-E2E-HTTP-001",
        _fully_modelled_constraints(),
    )
    client = _mount_operator_api(rebalance_service)
    response = client.post(
        "/api/v1/operator/network-rebalance/stores/STORE-101/netplan/solve",
        headers={"Idempotency-Key": "idem-http-contract-regen"},
        json={"actorRoleId": "expansionManager", "actorName": "王若寧"},
    )
    response.raise_for_status()
    contract = _disclosure_contract(response.json()["store"])
    DISCLOSURE_CONTRACT_FIXTURE.write_text(
        json.dumps(contract, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {DISCLOSURE_CONTRACT_FIXTURE}")
    if engine is not None:
        engine.close()


if __name__ == "__main__":
    _write_disclosure_contract_fixture()
