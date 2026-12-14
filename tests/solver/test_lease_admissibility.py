"""Dual-solver lease admissibility hard-constraint tests (ODP-FR-NET-002 / D18).

Covers:
1. Lease contract validation and strict None (UNMEASURED) vs 0.0 (measured zero) semantics.
2. Admissibility evaluation across all 5 actions: OPEN, KEEP, IMPROVE, MOVE, EXIT.
3. Counterfactual matrix TC-LEASE-01 .. TC-LEASE-04 verified identically in both
   Library MIP (pywraplp/SCIP) and Production CP-SAT (OR-Tools) solvers.
4. Fail-closed guards when lease enforcement is enabled with missing evaluation.
5. End-to-end production code path using the simulated 5-store pilot dataset
   (docs/evidence/human-decisions/ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json)
   persisted in SQLite durable storage (000039_core_store_leases_sqlite.sql),
   explicitly verified as SIMULATED_ONLY provenance and swappable for real data
   with zero code changes.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.netplan import (
    CandidateSiteInput,
    CandidateSiteLeaseTerms,
    ConstraintClass,
    ExistingStoreInput,
    InMemoryNetPlanRepository,
    LandlordConsentStatus,
    LeaseAdmissibilityChecker,
    LeaseAdmissibilityStatus,
    LeaseDataset,
    ManagementApprovalReceipt,
    ManagementBaselineInput,
    NetPlanApprovalError,
    NetPlanConstraints,
    NetPlanProductionExecutionError,
    NetPlanProductionExecutor,
    NetPlanScenario,
    NetPlanScenarioStatus,
    NetPlanService,
    NetworkAction,
    StoreLeaseContract,
    build_scenario_options,
    compute_solver_problem_hash,
    load_lease_dataset,
    parse_planning_horizon,
)
from shared.auth import Role
from shared.governance import (
    InMemoryDecisionPolicyRepository,
    default_netplan_disclosure_policy,
)
from shared.infrastructure.persistence import (
    DurableNetPlanRepository,
    SqliteDocumentStore,
    SqliteEngine,
    discover_migration_steps,
)
from solver.netplan import (
    STATUS_INFEASIBLE,
    STATUS_OPTIMAL,
    ActionOption,
    FixedManagementApprovalReceiptVerifier,
    solve_network_plan,
)
from tests.integration._authz import auth_headers

REPO_ROOT = Path(__file__).resolve().parents[2]
PILOT_LEASE_DATASET_PATH = (
    REPO_ROOT
    / "docs"
    / "evidence"
    / "human-decisions"
    / "ODP-NET002-LEASE-IMPLEMENTATION-001"
    / "pilot_simulated_leases.json"
)
EVAL_DATE = date(2026, 10, 1)
HORIZON = "2026Q4"
HORIZON_START, HORIZON_END = parse_planning_horizon(HORIZON)


def _scenario(
    options: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    *,
    scenario_id: str = "scn-lease-test",
    planning_horizon: str = HORIZON,
) -> NetPlanScenario:
    return NetPlanScenario(
        scenario_id=scenario_id,
        tenant_id="tenant-pilot",
        scenario_name="lease-admissibility-test",
        planning_horizon=planning_horizon,
        options_by_entity=options,
        constraints=constraints,
        status=NetPlanScenarioStatus.DRAFT,
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        correlation_id="corr-lease-test",
    )


def _solve_both(
    options: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    *,
    alternative_limit: int = 3,
    planning_horizon: str = HORIZON,
):
    mip_result = solve_network_plan(
        options_by_entity=options,
        constraints=constraints,
        alternative_limit=alternative_limit,
        isolate_process=False,
    )
    cpsat_exec = NetPlanProductionExecutor().execute(
        _scenario(options, constraints, planning_horizon=planning_horizon),
        alternative_limit=alternative_limit,
    )
    return mip_result, cpsat_exec.result, cpsat_exec.metadata


def _assert_dual_solver_parity(mip_result, cpsat_result) -> None:
    assert mip_result.solver_status == cpsat_result.solver_status
    assert mip_result.infeasible == cpsat_result.infeasible
    assert mip_result.modelled_constraint_classes == cpsat_result.modelled_constraint_classes
    assert mip_result.unmodelled_constraint_classes == cpsat_result.unmodelled_constraint_classes
    assert ConstraintClass.LEASE in mip_result.modelled_constraint_classes
    assert ConstraintClass.LEASE not in mip_result.unmodelled_constraint_classes
    assert ConstraintClass.LEASE in cpsat_result.modelled_constraint_classes
    assert ConstraintClass.LEASE not in cpsat_result.unmodelled_constraint_classes

    mip_sig = sorted((a.entity_id, a.action) for a in mip_result.selected_actions)
    cpsat_sig = sorted((a.entity_id, a.action) for a in cpsat_result.selected_actions)
    assert mip_sig == cpsat_sig
    assert mip_result.budget_usage == pytest.approx(cpsat_result.budget_usage, abs=0.01)
    assert mip_result.objective_value == pytest.approx(cpsat_result.objective_value, abs=0.01)
    assert [d.violated_constraint for d in mip_result.diagnostics] == [
        d.violated_constraint for d in cpsat_result.diagnostics
    ]


class TestLeaseContractAndAdmissibilityRules:
    """Unit verification for all 5 actions and None vs 0.0 semantics."""

    def test_planning_horizon_parsing(self) -> None:
        assert parse_planning_horizon("2026Q4") == (date(2026, 10, 1), date(2026, 12, 31))
        assert parse_planning_horizon("2027Q1") == (date(2027, 1, 1), date(2027, 3, 31))
        assert parse_planning_horizon("2026-10-01..2026-12-31") == (
            date(2026, 10, 1),
            date(2026, 12, 31),
        )
        with pytest.raises(ValueError):
            parse_planning_horizon("invalid-horizon")

    def test_open_action_measured_zero_missing_window_and_zoning(self) -> None:
        checker = LeaseAdmissibilityChecker()
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        candidates = dataset.candidates_by_id

        # Admissible with security deposit
        res_ok = checker.evaluate_candidate_site(
            candidates["CND-TPE-NORTH-01"],
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_open_cost=200_000.0,
        )
        assert res_ok.is_admissible
        assert res_ok.status is LeaseAdmissibilityStatus.FEASIBLE
        assert res_ok.adjusted_budget_cost == 605_000.0
        assert res_ok.is_simulated is True

        # Measured zero deposit (0.0) is accepted, distinct from None
        res_zero_dep = checker.evaluate_candidate_site(
            candidates["CND-TXG-CENTRAL-02"],
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_open_cost=150_000.0,
        )
        assert res_zero_dep.is_admissible
        assert res_zero_dep.status is LeaseAdmissibilityStatus.FEASIBLE
        assert res_zero_dep.adjusted_budget_cost == 150_000.0

        # Expired signing deadline -> INFEASIBLE_WINDOW
        res_expired = checker.evaluate_candidate_site(
            candidates["CND-KHH-EXPIRED-03"],
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_open_cost=150_000.0,
        )
        assert not res_expired.is_admissible
        assert res_expired.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert res_expired.fail_closed_triggered is True

        # Missing window / signing deadline -> UNMEASURED fail-closed
        missing_site = CandidateSiteLeaseTerms(
            candidate_site_id="CND-MISSING-01",
            listing_id="LST-MISS-01",
            available_from=None,
            signing_deadline=None,
            security_deposit=100_000.0,
            zoning_commercial_permitted=True,
            source_feed_id="SIMULATED_PILOT",
            source_snapshot_id="SNAP-MISS",
            is_simulated=True,
        )
        res_unmeasured = checker.evaluate_candidate_site(
            missing_site,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
        )
        assert not res_unmeasured.is_admissible
        assert res_unmeasured.status is LeaseAdmissibilityStatus.UNMEASURED
        assert res_unmeasured.fail_closed_triggered is True
        assert res_unmeasured.adjusted_budget_cost is None

        # Zoning not permitted -> INFEASIBLE_LANDLORD
        no_zoning = CandidateSiteLeaseTerms(
            candidate_site_id="CND-NOZONE-01",
            listing_id="LST-NOZONE-01",
            available_from=date(2026, 11, 1),
            signing_deadline=date(2026, 10, 20),
            security_deposit=100_000.0,
            zoning_commercial_permitted=False,
            source_feed_id="SIMULATED_PILOT",
            source_snapshot_id="SNAP-NOZONE",
            is_simulated=True,
        )
        res_zoning = checker.evaluate_candidate_site(
            no_zoning,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
        )
        assert not res_zoning.is_admissible
        assert res_zoning.status is LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD

    def test_keep_and_improve_action_rules(self) -> None:
        checker = LeaseAdmissibilityChecker()
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id

        # KEEP within term is FEASIBLE at 0.0 cost
        keep_tpe = checker.evaluate_existing_store(
            stores["STR-TPE-001"],
            NetworkAction.KEEP,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
        )
        assert keep_tpe.is_admissible
        assert keep_tpe.adjusted_budget_cost == 0.0

        # KEEP crossing expiry with no renewal -> INFEASIBLE_WINDOW
        expiring_no_renew = StoreLeaseContract(
            store_id="STR-EXP-01",
            lease_contract_id="SIM-EXP-01",
            lease_start_date=date(2021, 1, 1),
            lease_expiry_date=date(2026, 11, 15),
            monthly_rent=80_000.0,
            deposit_amount=240_000.0,
            break_clause_allowed=True,
            break_notice_months=1,
            early_termination_penalty=0.0,
            restoration_cost_estimate=0.0,
            renewal_option_flag=False,
            landlord_consent_status=LandlordConsentStatus.APPROVED,
            alteration_permitted=False,
            source_system="SIMULATED_PILOT",
            source_snapshot_id="SNAP-EXP",
            is_simulated=True,
        )
        keep_exp = checker.evaluate_existing_store(
            expiring_no_renew,
            NetworkAction.KEEP,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
        )
        assert not keep_exp.is_admissible
        assert keep_exp.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW

        # IMPROVE permitted + APPROVED -> FEASIBLE
        improve_tpe = checker.evaluate_existing_store(
            stores["STR-TPE-001"],
            NetworkAction.IMPROVE,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_improve_cost=180_000.0,
        )
        assert improve_tpe.is_admissible
        assert improve_tpe.adjusted_budget_cost == 180_000.0

        # IMPROVE with alteration_permitted=False -> INFEASIBLE_LANDLORD
        improve_khh = checker.evaluate_existing_store(
            stores["STR-KHH-002"],
            NetworkAction.IMPROVE,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_improve_cost=120_000.0,
        )
        assert not improve_khh.is_admissible
        assert improve_khh.status is LeaseAdmissibilityStatus.INFEASIBLE_LANDLORD

    def test_move_dual_side_overlap_and_grace_calculation(self) -> None:
        checker = LeaseAdmissibilityChecker(max_overlap_days=60)
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        source = dataset.stores_by_id["STR-TPE-001"]
        dest = dataset.candidates_by_id["CND-TPE-NORTH-01"]

        # STR-TPE-001 earliest break = 2026-10-01 + 90d = 2026-12-30;
        # CND-TPE-NORTH-01 available_from = 2026-11-15 -> overlap = 45 days.
        # Grace = 45 days -> uncovered overlap = 0 days.
        # Total = base(50k) + penalty(240k) + restoration(150k) + deposit(405k) + overlap_rent(0) = 845k
        res = checker.evaluate_move(
            source,
            dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        assert res.is_admissible
        assert res.status is LeaseAdmissibilityStatus.PENALTY_REQUIRED
        assert res.overlap_window_days == 45
        assert res.adjusted_budget_cost == 845_000.0

        # Tighter overlap cap (30 days < 45 days) -> INFEASIBLE_WINDOW
        res_tight = checker.evaluate_move(
            source,
            dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
            max_overlap_days=30,
        )
        assert not res_tight.is_admissible
        assert res_tight.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert res_tight.overlap_window_days == 45

        # Uncovered overlap rent when grace_days < overlap_days:
        # grace = 15d -> 30 uncovered days * (120,000 / 30) = 120,000 double rent
        short_grace_dest = replace(dest, fitout_grace_days=15)
        res_double_rent = checker.evaluate_move(
            source,
            short_grace_dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        assert res_double_rent.is_admissible
        assert res_double_rent.adjusted_budget_cost == 965_000.0

        # Missing either side -> UNMEASURED fail-closed
        assert (
            checker.evaluate_move(
                source, None, evaluation_date=EVAL_DATE, horizon_end=HORIZON_END
            ).status
            is LeaseAdmissibilityStatus.UNMEASURED
        )
        assert (
            checker.evaluate_move(
                None, dest, evaluation_date=EVAL_DATE, horizon_end=HORIZON_END
            ).status
            is LeaseAdmissibilityStatus.UNMEASURED
        )


class TestCounterfactualMatrixDualSolverParity:
    """TC-LEASE-01 through TC-LEASE-04 verified identically in MIP and CP-SAT."""

    def test_tc_lease_01_measured_zero_natural_expiry_exit_selected_by_both_solvers(
        self,
    ) -> None:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id
        options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-KHH-002",
                    baseline_gross_margin=-50_000.0,  # loss-making store -> EXIT optimal
                    improve_gross_margin_uplift=10_000.0,
                    improve_cost=100_000.0,
                    keep_risk=0.2,
                    exit_risk=0.1,
                    source_snapshot_ids=("snap-store-khh-002",),
                ),
            ),
            store_leases={"STR-KHH-002": stores["STR-KHH-002"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        exit_opt = next(o for o in options["STR-KHH-002"] if o.action is NetworkAction.EXIT)
        assert exit_opt.lease_admissibility is not None
        assert exit_opt.lease_admissibility.status is LeaseAdmissibilityStatus.FEASIBLE
        assert exit_opt.lease_admissibility.adjusted_budget_cost == 0.0

        constraints = NetPlanConstraints(
            max_budget=100_000.0,
            enforce_lease_admissibility=True,
        )
        mip, cpsat, meta = _solve_both(options, constraints)
        _assert_dual_solver_parity(mip, cpsat)
        assert mip.solver_status == STATUS_OPTIMAL
        assert mip.selected_actions[0].action is NetworkAction.EXIT
        assert mip.budget_usage == 0.0
        assert meta["lease_admissibility"]["simulated_data_only"] is True

    def test_tc_lease_02_unmeasured_exit_penalty_triggers_fail_closed_in_both_solvers(
        self,
    ) -> None:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id
        options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TXG-003",
                    baseline_gross_margin=-100_000.0,  # would pick EXIT if None were read as 0.0!
                    keep_risk=0.2,
                    exit_risk=0.1,
                    source_snapshot_ids=("snap-store-txg-003",),
                ),
            ),
            store_leases={"STR-TXG-003": stores["STR-TXG-003"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        exit_opt = next(o for o in options["STR-TXG-003"] if o.action is NetworkAction.EXIT)
        assert exit_opt.lease_admissibility is not None
        assert exit_opt.lease_admissibility.status is LeaseAdmissibilityStatus.UNMEASURED
        assert exit_opt.lease_admissibility.fail_closed_triggered is True
        assert exit_opt.lease_admissibility.adjusted_budget_cost is None

        # 1. With all actions available, neither solver may select EXIT (must pick KEEP/IMPROVE)
        constraints = NetPlanConstraints(
            max_budget=100_000.0,
            enforce_lease_admissibility=True,
        )
        mip, cpsat, _ = _solve_both(options, constraints)
        _assert_dual_solver_parity(mip, cpsat)
        assert mip.selected_actions[0].action is not NetworkAction.EXIT
        assert all(
            a.action is not NetworkAction.EXIT
            for alt in mip.alternatives
            for a in alt.actions
        )
        assert all(
            a.action is not NetworkAction.EXIT
            for alt in cpsat.alternatives
            for a in alt.actions
        )

        # 2. When only EXIT is offered, both solvers return STATUS_INFEASIBLE with DIAG_LEASE_INADMISSIBLE
        exit_only = {"STR-TXG-003": (exit_opt,)}
        mip_inf, cpsat_inf, _ = _solve_both(exit_only, constraints)
        _assert_dual_solver_parity(mip_inf, cpsat_inf)
        assert mip_inf.solver_status == STATUS_INFEASIBLE
        assert mip_inf.infeasible is True
        assert any(
            d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
            for d in mip_inf.diagnostics
        )

    def test_tc_lease_03_high_termination_penalty_crowds_out_budget_in_both_solvers(
        self,
    ) -> None:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id
        # STR-NTPC-004 has penalty 500k + restoration 100k = 600k > max_budget 300k
        options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-NTPC-004",
                    baseline_gross_margin=-200_000.0,  # EXIT preferred on GM if budget allowed
                    improve_gross_margin_uplift=50_000.0,
                    improve_cost=400_000.0,
                    keep_risk=0.2,
                    exit_risk=0.1,
                    source_snapshot_ids=("snap-store-ntpc-004",),
                ),
            ),
            store_leases={"STR-NTPC-004": stores["STR-NTPC-004"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        exit_opt = next(o for o in options["STR-NTPC-004"] if o.action is NetworkAction.EXIT)
        assert exit_opt.lease_admissibility is not None
        assert exit_opt.lease_admissibility.status is LeaseAdmissibilityStatus.PENALTY_REQUIRED
        assert exit_opt.lease_admissibility.adjusted_budget_cost == 600_000.0

        # Under max_budget=300k, EXIT is crowded out -> both solvers select KEEP
        tight_constraints = NetPlanConstraints(
            max_budget=300_000.0,
            enforce_lease_admissibility=True,
        )
        mip_tight, cpsat_tight, _ = _solve_both(options, tight_constraints)
        _assert_dual_solver_parity(mip_tight, cpsat_tight)
        assert mip_tight.solver_status == STATUS_OPTIMAL
        assert mip_tight.selected_actions[0].action is NetworkAction.KEEP

        # Counterfactual: when max_budget=650k covers the 600k exit cost, both select EXIT
        ample_constraints = NetPlanConstraints(
            max_budget=650_000.0,
            enforce_lease_admissibility=True,
        )
        mip_ample, cpsat_ample, _ = _solve_both(options, ample_constraints)
        _assert_dual_solver_parity(mip_ample, cpsat_ample)
        assert mip_ample.solver_status == STATUS_OPTIMAL
        assert mip_ample.selected_actions[0].action is NetworkAction.EXIT
        assert mip_ample.budget_usage == 600_000.0

        # When EXIT is mandatory under tight budget -> INFEASIBLE with DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY
        forced_exit_constraints = NetPlanConstraints(
            max_budget=300_000.0,
            min_action_counts={NetworkAction.EXIT: 1},
            enforce_lease_admissibility=True,
        )
        mip_inf, cpsat_inf, _ = _solve_both(options, forced_exit_constraints)
        _assert_dual_solver_parity(mip_inf, cpsat_inf)
        assert mip_inf.solver_status == STATUS_INFEASIBLE
        assert any(
            d.violated_constraint == "DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY"
            for d in mip_inf.diagnostics
        )

    def test_tc_lease_04_move_dual_side_expired_signing_deadline_excluded_in_both_solvers(
        self,
    ) -> None:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id
        candidates = dataset.candidates_by_id

        # Source STR-TPE-001 (valid break) -> Dest CND-KHH-EXPIRED-03 (signing_deadline expired)
        expired_move_options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    move_gross_margin_uplift=500_000.0,  # huge uplift to tempt solver into MOVE
                    move_cost=50_000.0,
                    move_destination_site_id="CND-KHH-EXPIRED-03",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
            ),
            store_leases={"STR-TPE-001": stores["STR-TPE-001"]},
            candidate_leases={"CND-KHH-EXPIRED-03": candidates["CND-KHH-EXPIRED-03"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        move_opt = next(
            o for o in expired_move_options["STR-TPE-001"] if o.action is NetworkAction.MOVE
        )
        assert move_opt.lease_admissibility is not None
        assert move_opt.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert move_opt.lease_admissibility.fail_closed_triggered is True

        constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            enforce_lease_admissibility=True,
        )
        mip_exp, cpsat_exp, _ = _solve_both(expired_move_options, constraints)
        _assert_dual_solver_parity(mip_exp, cpsat_exp)
        assert mip_exp.selected_actions[0].action is not NetworkAction.MOVE

        # Counterfactual: swap destination to valid CND-TPE-NORTH-01 -> both solvers select MOVE
        valid_move_options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    move_gross_margin_uplift=500_000.0,
                    move_cost=50_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
            ),
            store_leases={"STR-TPE-001": stores["STR-TPE-001"]},
            candidate_leases={"CND-TPE-NORTH-01": candidates["CND-TPE-NORTH-01"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        mip_ok, cpsat_ok, _ = _solve_both(valid_move_options, constraints)
        _assert_dual_solver_parity(mip_ok, cpsat_ok)
        assert mip_ok.selected_actions[0].action is NetworkAction.MOVE
        assert mip_ok.budget_usage == 845_000.0

        # Overlap cap tightening (30 days < 45 days overlap) rejects MOVE in both solvers
        tight_overlap_constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            enforce_lease_admissibility=True,
            max_lease_overlap_days=30,
        )
        mip_cap, cpsat_cap, _ = _solve_both(valid_move_options, tight_overlap_constraints)
        _assert_dual_solver_parity(mip_cap, cpsat_cap)
        assert mip_cap.selected_actions[0].action is not NetworkAction.MOVE


class TestFailClosedUndeclaredLeaseEvaluation:
    """Enforcing LEASE without lease_admissibility metadata must fail closed."""

    def test_undeclared_lease_admissibility_refused_in_mip_isolated_and_cpsat(self) -> None:
        options = {
            "STR-TPE-001": (
                ActionOption(
                    entity_id="STR-TPE-001",
                    action=NetworkAction.KEEP,
                    expected_gross_margin=200_000.0,
                    budget_cost=0.0,
                    risk_score=0.1,
                    source_snapshot_ids=("snap-1",),
                    # lease_admissibility intentionally omitted (None)
                ),
            )
        }
        constraints = NetPlanConstraints(
            max_budget=500_000.0,
            enforce_lease_admissibility=True,
        )
        # MIP with process isolation
        with pytest.raises(ValueError, match="lease_admissibility"):
            solve_network_plan(
                options_by_entity=options,
                constraints=constraints,
                isolate_process=True,
            )
        # Production CP-SAT
        with pytest.raises(NetPlanProductionExecutionError, match="lease_admissibility"):
            NetPlanProductionExecutor().execute(
                _scenario(options, constraints),
                alternative_limit=1,
            )


class TestEndToEndProductionPathWithSimulatedPilotDataset:
    """Loads pilot_simulated_leases.json through DurableNetPlanRepository + NetPlanService."""

    def test_end_to_end_sql_persistence_dual_solvers_and_zero_code_real_swap(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "netplan_leases.sqlite3"
        tenant_id = "tenant-pilot-odp"

        # 1. Ingest the 5-store simulated pilot dataset into real SQLite durable tables
        engine1 = SqliteEngine(db_path)
        repo1 = DurableNetPlanRepository(SqliteDocumentStore(engine1))
        service1 = NetPlanService(repository=repo1)
        loaded = service1.load_lease_dataset(tenant_id, PILOT_LEASE_DATASET_PATH)
        assert len(loaded.existing_stores) == 5
        assert len(loaded.candidate_sites) == 3
        assert loaded.any_simulated is True
        engine1.close()

        # 2. Reopen database to verify durable SQL storage & NULL vs 0.0 fidelity
        engine2 = SqliteEngine(db_path)
        repo2 = DurableNetPlanRepository(SqliteDocumentStore(engine2))
        persisted_khh = repo2.get_store_lease(tenant_id, "STR-KHH-002")
        persisted_txg = repo2.get_store_lease(tenant_id, "STR-TXG-003")
        assert persisted_khh is not None
        assert persisted_khh.early_termination_penalty == 0.0
        assert persisted_khh.restoration_cost_estimate == 0.0
        assert persisted_khh.effective_is_simulated is True
        assert persisted_txg is not None
        assert persisted_txg.early_termination_penalty is None
        assert persisted_txg.restoration_cost_estimate is None

        pilot_stores = (
            ExistingStoreInput(
                store_id="STR-TPE-001",
                baseline_gross_margin=400_000.0,
                improve_gross_margin_uplift=120_000.0,
                improve_cost=150_000.0,
                move_gross_margin_uplift=220_000.0,
                move_cost=50_000.0,
                move_destination_site_id="CND-TPE-NORTH-01",
                source_snapshot_ids=("store-tpe-001",),
            ),
            ExistingStoreInput(
                store_id="STR-KHH-002",
                baseline_gross_margin=-40_000.0,
                improve_gross_margin_uplift=10_000.0,
                improve_cost=80_000.0,
                source_snapshot_ids=("store-khh-002",),
            ),
            ExistingStoreInput(
                store_id="STR-TXG-003",
                baseline_gross_margin=-20_000.0,  # unmeasured EXIT -> blocked fail-closed
                improve_gross_margin_uplift=60_000.0,
                improve_cost=90_000.0,
                source_snapshot_ids=("store-txg-003",),
            ),
            ExistingStoreInput(
                store_id="STR-NTPC-004",
                baseline_gross_margin=-80_000.0,  # 600k EXIT penalty crowded out by budget
                improve_gross_margin_uplift=100_000.0,
                improve_cost=120_000.0,
                source_snapshot_ids=("store-ntpc-004",),
            ),
            ExistingStoreInput(
                store_id="STR-TNN-005",
                baseline_gross_margin=-30_000.0,  # break_clause_allowed=False -> EXIT/IMPROVE blocked
                improve_gross_margin_uplift=90_000.0,
                improve_cost=50_000.0,
                source_snapshot_ids=("store-tnn-005",),
            ),
        )
        pilot_candidates = (
            CandidateSiteInput(
                candidate_site_id="CND-TPE-NORTH-01",
                expected_gross_margin=260_000.0,
                open_cost=150_000.0,
                risk_score=0.2,
                source_snapshot_ids=("cand-tpe-north-01",),
            ),
            CandidateSiteInput(
                candidate_site_id="CND-TXG-CENTRAL-02",
                expected_gross_margin=210_000.0,
                open_cost=120_000.0,
                risk_score=0.18,
                source_snapshot_ids=("cand-txg-central-02",),
            ),
            CandidateSiteInput(
                candidate_site_id="CND-KHH-EXPIRED-03",
                expected_gross_margin=900_000.0,  # huge GM, but signing deadline expired -> excluded!
                open_cost=50_000.0,
                risk_score=0.1,
                source_snapshot_ids=("cand-khh-expired-03",),
            ),
        )
        constraints = NetPlanConstraints(
            max_budget=550_000.0,
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )

        # 3. Solve through Library MIP path
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        mip_service = NetPlanService(repository=repo2, runtime_mode="dev")
        mip_scenario = mip_service.create_scenario(
            tenant_id=tenant_id,
            scenario_name="Pilot Simulated Lease Run (MIP)",
            planning_horizon=HORIZON,
            constraints=constraints,
            existing_stores=pilot_stores,
            candidate_sites=pilot_candidates,
            correlation_id="corr-pilot-mip",
            evaluation_date=EVAL_DATE,
        )
        mip_solve = mip_service.solve(mip_scenario.scenario_id, alternative_limit=2)

        # 4. Solve through Production CP-SAT path using the exact same DB rows
        cpsat_service = NetPlanService(
            repository=repo2,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        cpsat_scenario = cpsat_service.create_scenario(
            tenant_id=tenant_id,
            scenario_name="Pilot Simulated Lease Run (CP-SAT)",
            planning_horizon=HORIZON,
            constraints=constraints,
            existing_stores=pilot_stores,
            candidate_sites=pilot_candidates,
            correlation_id="corr-pilot-cpsat",
            evaluation_date=EVAL_DATE,
        )
        cpsat_solve = cpsat_service.solve(cpsat_scenario.scenario_id, alternative_limit=2)

        # 5. Assert 100% dual-solver parity and every lease hard constraint honoured
        _assert_dual_solver_parity(mip_solve.result, cpsat_solve.result)
        selected_by_entity = {
            a.entity_id: a.action for a in cpsat_solve.result.selected_actions
        }
        assert selected_by_entity["STR-KHH-002"] is NetworkAction.EXIT
        assert selected_by_entity["STR-TXG-003"] is not NetworkAction.EXIT
        assert selected_by_entity["STR-TNN-005"] is NetworkAction.KEEP
        assert selected_by_entity["CND-KHH-EXPIRED-03"] is NetworkAction.KEEP  # deferred, never OPEN
        assert selected_by_entity["CND-TXG-CENTRAL-02"] is NetworkAction.OPEN  # measured-zero deposit

        # 6. Receipts & metadata MUST disclose SIMULATED_ONLY provenance
        for solve_record in (mip_solve, cpsat_solve):
            lease_meta = solve_record.execution_metadata["lease_admissibility"]
            assert lease_meta["enforced"] is True
            assert lease_meta["simulated_data_only"] is True
            assert lease_meta["data_provenance"] == "SIMULATED_ONLY"
            assert "SIMULATED" in lease_meta["validation_notice"]

        # 7. Zero-code-change real-data replacement proof: replace rows with authoritative export
        real_tenant = "tenant-real-swap-proof"
        repo2.save_store_lease(
            real_tenant,
            StoreLeaseContract(
                store_id="STR-KHH-002",
                lease_contract_id="CNT-SAP-2026-KHH002",
                lease_start_date=date(2021, 6, 1),
                lease_expiry_date=date(2026, 10, 15),
                monthly_rent=85_000.0,
                deposit_amount=255_000.0,
                break_clause_allowed=True,
                break_notice_months=1,
                early_termination_penalty=0.0,
                restoration_cost_estimate=0.0,
                renewal_option_flag=True,
                landlord_consent_status=LandlordConsentStatus.APPROVED,
                alteration_permitted=False,
                source_system="ERP_SAP",
                source_snapshot_id="SNAP-SAP-20261201-01",
                is_simulated=False,
            ),
        )
        real_scenario = cpsat_service.create_scenario(
            tenant_id=real_tenant,
            scenario_name="Real Data Swap Proof",
            planning_horizon=HORIZON,
            constraints=NetPlanConstraints(
                max_budget=100_000.0, enforce_lease_admissibility=True
            ),
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-KHH-002",
                    baseline_gross_margin=-40_000.0,
                    source_snapshot_ids=("store-khh-002",),
                ),
            ),
            correlation_id="corr-real-swap",
            evaluation_date=EVAL_DATE,
        )
        real_solve = cpsat_service.solve(real_scenario.scenario_id, alternative_limit=1)
        assert real_solve.result.selected_actions[0].action is NetworkAction.EXIT
        assert real_solve.execution_metadata["lease_admissibility"]["simulated_data_only"] is False
        assert real_solve.execution_metadata["lease_admissibility"]["data_provenance"] == "AUTHORITATIVE"
        engine2.close()


class TestLeaseMigrationDiscovery:
    """Ensures Alembic migration 0032 and SQL DDL are properly wired."""

    def test_alembic_revision_0032_is_discovered_with_sql_companion(self) -> None:
        migrations_dir = REPO_ROOT / "infra" / "db" / "migrations" / "versions"
        steps = discover_migration_steps(migrations_dir)
        step_0032 = next((s for s in steps if s.revision == "0032"), None)
        assert step_0032 is not None
        asset_paths = [asset.path for asset in step_0032.assets]
        assert any(p.endswith("0032_core_store_leases.py") for p in asset_paths)
        assert any(p.endswith("000039_core_store_leases.sql") for p in asset_paths)


class TestReviewRegressionsR1ToR5:
    """Targeted regressions and counterfactuals for review findings R1-R5."""

    def test_r1_update_scenario_horizon_only_and_api_reevaluates_lease_admissibility(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R1: updating planning_horizon alone (service & PUT API) re-evaluates all options."""
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        db_path = tmp_path / "r1_update_leases.sqlite3"
        tenant_id = "tenant-r1"
        engine = SqliteEngine(db_path)
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))

        mip_service = NetPlanService(repository=repo, runtime_mode="dev")
        cpsat_service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        mip_service.load_lease_dataset(tenant_id, PILOT_LEASE_DATASET_PATH)

        cand = CandidateSiteInput(
            candidate_site_id="CND-TPE-NORTH-01",
            expected_gross_margin=300_000.0,
            open_cost=150_000.0,
            risk_score=0.2,
            source_snapshot_ids=("cand-tpe-north-01",),
        )
        constraints = NetPlanConstraints(
            max_budget=1_000_000.0,
            min_action_counts={NetworkAction.OPEN: 1},
            enforce_lease_admissibility=True,
        )

        # Direct fresh 2027Q1 baseline must be infeasible (signing_deadline 2026-10-31 expired)
        direct_2027 = mip_service.create_scenario(
            tenant_id=tenant_id,
            scenario_name="Direct 2027Q1",
            planning_horizon="2027Q1",
            constraints=constraints,
            candidate_sites=(cand,),
            correlation_id="corr-r1-direct",
        )
        direct_solve = mip_service.solve(direct_2027.scenario_id)
        assert direct_solve.result.solver_status == STATUS_INFEASIBLE

        # Create in 2026Q4 -> optimal/OPEN, then update ONLY planning_horizon -> 2027Q1
        for label, service in (("mip", mip_service), ("cpsat", cpsat_service)):
            scenario = service.create_scenario(
                tenant_id=tenant_id,
                scenario_name=f"Update Horizon {label}",
                planning_horizon="2026Q4",
                constraints=constraints,
                candidate_sites=(cand,),
                correlation_id=f"corr-r1-{label}",
            )
            solve_q4 = service.solve(scenario.scenario_id)
            assert solve_q4.result.solver_status == STATUS_OPTIMAL
            assert solve_q4.result.selected_actions[0].action is NetworkAction.OPEN
            assert solve_q4.result.budget_usage == 555_000.0

            updated = service.update_scenario(
                scenario.scenario_id,
                planning_horizon="2027Q1",
            )
            open_opt = next(
                o for o in updated.options_by_entity["CND-TPE-NORTH-01"] if o.action is NetworkAction.OPEN
            )
            assert open_opt.lease_admissibility is not None
            assert open_opt.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
            assert "signing_deadline" in open_opt.lease_admissibility.reason
            solve_q1 = service.solve(updated.scenario_id)
            assert solve_q1.result.solver_status == STATUS_INFEASIBLE
            assert solve_q1.result.infeasible is True

            # Roundtrip back to 2026Q4: deposit must NOT be double-counted and snapshots stay clean
            reverted = service.update_scenario(
                scenario.scenario_id,
                planning_horizon="2026Q4",
            )
            reverted_open = next(
                o for o in reverted.options_by_entity["CND-TPE-NORTH-01"] if o.action is NetworkAction.OPEN
            )
            assert reverted_open.budget_cost == 555_000.0
            assert reverted_open.source_snapshot_ids == (
                "cand-tpe-north-01",
                "SNAP-SIM-CAND-20261201-01",
            )
            solve_reverted = service.solve(reverted.scenario_id)
            assert solve_reverted.result.solver_status == STATUS_OPTIMAL
            assert solve_reverted.result.budget_usage == 555_000.0

        # HTTP API regression: PUT /api/v1/netplan/scenarios/{id} changing only planning_horizon
        client = TestClient(
            create_app(netplan_repository=repo),
            headers=auth_headers(Role.EXECUTIVE),
        )

        create_resp = client.post(
            "/api/v1/netplan/scenarios",
            json={
                "tenant_id": tenant_id,
                "scenario_name": "API Horizon Reeval",
                "planning_horizon": "2026Q4",
                "constraints": {
                    "max_budget": 1_000_000.0,
                    "min_action_counts": {"OPEN": 1},
                    "enforce_lease_admissibility": True,
                },
                "candidate_sites": [
                    {
                        "candidate_site_id": "CND-TPE-NORTH-01",
                        "expected_gross_margin": 300_000.0,
                        "open_cost": 150_000.0,
                        "risk_score": 0.2,
                        "source_snapshot_ids": ["cand-tpe-north-01"],
                    }
                ],
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        api_scenario_id = create_resp.json()["scenario_id"]

        solve_resp_q4 = client.post(f"/api/v1/netplan/scenarios/{api_scenario_id}/solve", json={})
        assert solve_resp_q4.status_code == 200, solve_resp_q4.text
        assert solve_resp_q4.json()["result"]["solver_status"] == STATUS_OPTIMAL

        put_resp = client.put(
            f"/api/v1/netplan/scenarios/{api_scenario_id}",
            json={"planning_horizon": "2027Q1"},
        )
        assert put_resp.status_code == 200, put_resp.text
        put_open = next(
            opt
            for opt in put_resp.json()["options_by_entity"]["CND-TPE-NORTH-01"]
            if opt["action"] == "OPEN"
        )
        assert put_open["lease_admissibility"]["status"] == "INFEASIBLE_WINDOW"

        solve_resp_q1 = client.post(f"/api/v1/netplan/scenarios/{api_scenario_id}/solve", json={})
        assert solve_resp_q1.status_code == 200, solve_resp_q1.text
        assert solve_resp_q1.json()["result"]["solver_status"] == STATUS_INFEASIBLE
        assert solve_resp_q1.json()["result"]["infeasible"] is True

        # R4 at HTTP API boundary: string "false" for enforce_lease_admissibility is rejected (422)
        bad_bool_resp = client.put(
            f"/api/v1/netplan/scenarios/{api_scenario_id}",
            json={
                "constraints": {
                    "max_budget": 1_000_000.0,
                    "enforce_lease_admissibility": "false",
                }
            },
        )
        assert bad_bool_resp.status_code == 422
        engine.close()

    def test_r1_update_scenario_partial_entity_and_enable_disable_transitions(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R1: partial entity updates, disabled->enabled, overlap tightening, and enabled->disabled."""
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo, runtime_mode="dev")
        tenant_id = "tenant-r1-partial"
        service.load_lease_dataset(tenant_id, PILOT_LEASE_DATASET_PATH)

        store = ExistingStoreInput(
            store_id="STR-TPE-001",
            baseline_gross_margin=300_000.0,
            move_gross_margin_uplift=500_000.0,
            move_cost=50_000.0,
            move_destination_site_id="CND-TPE-NORTH-01",
            source_snapshot_ids=("store-tpe-001",),
        )
        cand = CandidateSiteInput(
            candidate_site_id="CND-TPE-NORTH-01",
            expected_gross_margin=260_000.0,
            open_cost=150_000.0,
            risk_score=0.2,
            source_snapshot_ids=("cand-tpe-north-01",),
        )

        # 1. Start with lease enforcement DISABLED
        scenario = service.create_scenario(
            tenant_id=tenant_id,
            scenario_name="Enable Transition",
            planning_horizon="2026Q4",
            constraints=NetPlanConstraints(max_budget=2_000_000.0, enforce_lease_admissibility=False),
            existing_stores=(store,),
            candidate_sites=(cand,),
            correlation_id="corr-r1-enable",
        )
        assert all(
            opt.lease_admissibility is None
            for opts in scenario.options_by_entity.values()
            for opt in opts
        )

        # 2. Flip enforce_lease_admissibility False -> True without resupplying entities
        enabled = service.update_scenario(
            scenario.scenario_id,
            constraints=NetPlanConstraints(
                max_budget=2_000_000.0,
                enforce_lease_admissibility=True,
                max_lease_overlap_days=60,
            ),
        )
        move_opt = next(o for o in enabled.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.MOVE)
        open_opt = next(o for o in enabled.options_by_entity["CND-TPE-NORTH-01"] if o.action is NetworkAction.OPEN)
        assert move_opt.destination_site_id == "CND-TPE-NORTH-01"
        assert move_opt.lease_admissibility is not None
        assert move_opt.lease_admissibility.is_admissible
        assert move_opt.budget_cost == 845_000.0
        assert open_opt.lease_admissibility is not None
        assert open_opt.lease_admissibility.is_admissible
        assert open_opt.budget_cost == 555_000.0

        # 3. Tighten ONLY max_lease_overlap_days (60 -> 30) -> retained MOVE (45d overlap) becomes infeasible
        tightened = service.update_scenario(
            scenario.scenario_id,
            constraints=NetPlanConstraints(
                max_budget=2_000_000.0,
                enforce_lease_admissibility=True,
                max_lease_overlap_days=30,
            ),
        )
        tight_move = next(
            o for o in tightened.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.MOVE
        )
        assert tight_move.lease_admissibility is not None
        assert tight_move.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW

        # 4. Update ONLY existing_stores + planning_horizon="2027Q1" -> retained candidate MUST also re-evaluate
        partial_store_update = service.update_scenario(
            scenario.scenario_id,
            planning_horizon="2027Q1",
            existing_stores=(store,),
        )
        retained_open = next(
            o
            for o in partial_store_update.options_by_entity["CND-TPE-NORTH-01"]
            if o.action is NetworkAction.OPEN
        )
        assert retained_open.lease_admissibility is not None
        assert retained_open.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW

        # 5. Update ONLY candidate_sites + planning_horizon="2026Q4" + overlap=60 -> retained store re-evaluates too
        partial_cand_update = service.update_scenario(
            scenario.scenario_id,
            planning_horizon="2026Q4",
            constraints=NetPlanConstraints(
                max_budget=2_000_000.0,
                enforce_lease_admissibility=True,
                max_lease_overlap_days=60,
            ),
            candidate_sites=(cand,),
        )
        retained_move = next(
            o for o in partial_cand_update.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.MOVE
        )
        assert retained_move.lease_admissibility is not None
        assert retained_move.lease_admissibility.is_admissible
        assert retained_move.budget_cost == 845_000.0

        # 6. Turn lease enforcement OFF -> lease_admissibility stripped and base budget restored
        disabled = service.update_scenario(
            scenario.scenario_id,
            constraints=NetPlanConstraints(
                max_budget=2_000_000.0,
                enforce_lease_admissibility=False,
            ),
        )
        disabled_move = next(
            o for o in disabled.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.MOVE
        )
        disabled_open = next(
            o for o in disabled.options_by_entity["CND-TPE-NORTH-01"] if o.action is NetworkAction.OPEN
        )
        assert disabled_move.lease_admissibility is None
        assert disabled_move.budget_cost == 50_000.0
        assert disabled_open.lease_admissibility is None
        assert disabled_open.budget_cost == 150_000.0

    def test_r2_destination_site_mutual_exclusion_open_vs_move_and_multi_store_move(
        self,
    ) -> None:
        """R2: neither MIP nor CP-SAT (nor alternatives/robust) may double-occupy a destination site."""
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        stores = dataset.stores_by_id
        candidates = dataset.candidates_by_id

        # 1. Exact Codex repro: STR-TPE-001 -> CND-TPE-NORTH-01 + CND-TPE-NORTH-01 OPEN, wide budget 2M
        options_move_dominant = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    improve_gross_margin_uplift=100_000.0,
                    improve_cost=150_000.0,
                    move_gross_margin_uplift=700_000.0,  # MOVE clearly dominates IMPROVE + OPEN
                    move_cost=50_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
            ),
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TPE-NORTH-01",
                    expected_gross_margin=260_000.0,
                    open_cost=150_000.0,
                    risk_score=0.2,
                    source_snapshot_ids=("snap-cand-tpe-north-01",),
                ),
            ),
            store_leases={"STR-TPE-001": stores["STR-TPE-001"]},
            candidate_leases={"CND-TPE-NORTH-01": candidates["CND-TPE-NORTH-01"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        wide_budget = NetPlanConstraints(
            max_budget=2_000_000.0,
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )
        mip, cpsat, meta = _solve_both(options_move_dominant, wide_budget, alternative_limit=5)
        _assert_dual_solver_parity(mip, cpsat)
        assert mip.solver_status == STATUS_OPTIMAL
        selected_map = {a.entity_id: a.action for a in mip.selected_actions}
        assert selected_map == {
            "STR-TPE-001": NetworkAction.MOVE,
            "CND-TPE-NORTH-01": NetworkAction.KEEP,
        }
        assert mip.budget_usage == 845_000.0

        # Neither primary nor ANY alternative nor CVXPY robust may pick both OPEN and MOVE on same site
        for result in (mip, cpsat):
            for alt in result.alternatives:
                alt_map = {a.entity_id: a.action for a in alt.actions}
                assert not (
                    alt_map.get("STR-TPE-001") is NetworkAction.MOVE
                    and alt_map.get("CND-TPE-NORTH-01") is NetworkAction.OPEN
                )
        robust_ids = set(meta["engines"]["robust"]["selected_action_ids"])
        assert not (
            "STR-TPE-001:MOVE" in robust_ids and "CND-TPE-NORTH-01:OPEN" in robust_ids
        )

        # 2. Counterfactual: when OPEN + IMPROVE beats MOVE alone, both pick IMPROVE + OPEN (never both)
        options_open_dominant = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    improve_gross_margin_uplift=200_000.0,
                    improve_cost=150_000.0,
                    move_gross_margin_uplift=250_000.0,
                    move_cost=50_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
            ),
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TPE-NORTH-01",
                    expected_gross_margin=400_000.0,
                    open_cost=150_000.0,
                    risk_score=0.2,
                    source_snapshot_ids=("snap-cand-tpe-north-01",),
                ),
            ),
            store_leases={"STR-TPE-001": stores["STR-TPE-001"]},
            candidate_leases={"CND-TPE-NORTH-01": candidates["CND-TPE-NORTH-01"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        mip_open, cpsat_open, _ = _solve_both(options_open_dominant, wide_budget)
        _assert_dual_solver_parity(mip_open, cpsat_open)
        assert {a.entity_id: a.action for a in mip_open.selected_actions} == {
            "STR-TPE-001": NetworkAction.IMPROVE,
            "CND-TPE-NORTH-01": NetworkAction.OPEN,
        }

        # 3. Multi-store MOVE contention: two stores targeting the same site + candidate OPEN
        multi_move_options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    move_gross_margin_uplift=900_000.0,
                    move_cost=50_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
                ExistingStoreInput(
                    store_id="STR-NTPC-004",
                    baseline_gross_margin=300_000.0,
                    move_gross_margin_uplift=600_000.0,
                    move_cost=50_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-ntpc-004",),
                ),
            ),
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TPE-NORTH-01",
                    expected_gross_margin=400_000.0,
                    open_cost=150_000.0,
                    risk_score=0.2,
                    source_snapshot_ids=("snap-cand-tpe-north-01",),
                ),
            ),
            store_leases={
                "STR-TPE-001": stores["STR-TPE-001"],
                "STR-NTPC-004": stores["STR-NTPC-004"],
            },
            candidate_leases={"CND-TPE-NORTH-01": candidates["CND-TPE-NORTH-01"]},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        very_wide_budget = NetPlanConstraints(
            max_budget=3_000_000.0,
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )
        mip_multi, cpsat_multi, _ = _solve_both(multi_move_options, very_wide_budget, alternative_limit=5)
        _assert_dual_solver_parity(mip_multi, cpsat_multi)
        assert mip_multi.solver_status == STATUS_OPTIMAL
        occupants = [
            a
            for a in mip_multi.selected_actions
            if (a.action is NetworkAction.OPEN and a.entity_id == "CND-TPE-NORTH-01")
            or (a.action is NetworkAction.MOVE and a.destination_site_id == "CND-TPE-NORTH-01")
        ]
        assert len(occupants) == 1
        assert occupants[0].entity_id == "STR-TPE-001"
        assert occupants[0].action is NetworkAction.MOVE

        # 4. Forced conflict (min OPEN=1 AND min MOVE=1 onto same single site) -> infeasible in both
        conflict_constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            min_action_counts={NetworkAction.OPEN: 1, NetworkAction.MOVE: 1},
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )
        mip_conf, cpsat_conf, _ = _solve_both(options_move_dominant, conflict_constraints)
        _assert_dual_solver_parity(mip_conf, cpsat_conf)
        assert mip_conf.solver_status == STATUS_INFEASIBLE
        assert any(
            d.violated_constraint == "destination_site_exclusivity"
            for d in mip_conf.diagnostics
        )

    def test_r3_not_yet_effective_lease_start_date_rejected_across_all_actions(self) -> None:
        """R3: contracts whose lease_start_date > evaluation_date are rejected as INFEASIBLE_WINDOW."""
        checker = LeaseAdmissibilityChecker()
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        future_store = replace(
            dataset.stores_by_id["STR-TPE-001"],
            lease_start_date=date(2027, 1, 1),
            lease_expiry_date=date(2029, 12, 31),
        )
        mid_horizon_store = replace(
            dataset.stores_by_id["STR-TPE-001"],
            lease_start_date=date(2026, 11, 15),
            lease_expiry_date=date(2029, 12, 31),
        )
        dest = dataset.candidates_by_id["CND-TPE-NORTH-01"]

        for store_case in (future_store, mid_horizon_store):
            for action in (NetworkAction.KEEP, NetworkAction.IMPROVE, NetworkAction.EXIT):
                res = checker.evaluate_existing_store(
                    store_case,
                    action,
                    evaluation_date=EVAL_DATE,
                    horizon_end=HORIZON_END,
                    base_improve_cost=100_000.0,
                )
                assert not res.is_admissible
                assert res.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
                assert res.fail_closed_triggered is True
                assert res.adjusted_budget_cost is None

            move_res = checker.evaluate_move(
                store_case,
                dest,
                evaluation_date=EVAL_DATE,
                horizon_end=HORIZON_END,
                base_move_cost=50_000.0,
            )
            assert not move_res.is_admissible
            assert move_res.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
            assert move_res.fail_closed_triggered is True

        # Counterfactual: lease_start_date == evaluation_date is active and FEASIBLE
        boundary_store = replace(
            dataset.stores_by_id["STR-TPE-001"],
            lease_start_date=EVAL_DATE,
            lease_expiry_date=date(2029, 12, 31),
        )
        assert checker.evaluate_existing_store(
            boundary_store,
            NetworkAction.KEEP,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
        ).is_admissible
        assert checker.evaluate_existing_store(
            boundary_store,
            NetworkAction.IMPROVE,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_improve_cost=100_000.0,
        ).is_admissible

        # Dual-solver verification: future-start store has zero admissible actions -> INFEASIBLE
        options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-TPE-001",
                    baseline_gross_margin=300_000.0,
                    move_destination_site_id="CND-TPE-NORTH-01",
                    source_snapshot_ids=("snap-store-tpe-001",),
                ),
            ),
            store_leases={"STR-TPE-001": future_store},
            candidate_leases={"CND-TPE-NORTH-01": dest},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            enforce_lease_admissibility=True,
        )
        mip, cpsat, _ = _solve_both(options, constraints)
        _assert_dual_solver_parity(mip, cpsat)
        assert mip.solver_status == STATUS_INFEASIBLE
        assert any(d.violated_constraint == "DIAG_LEASE_INADMISSIBLE" for d in mip.diagnostics)

    def test_r4_boolean_string_inputs_rejected_fail_closed_in_ingestion(
        self,
        tmp_path: Path,
    ) -> None:
        """R4: string booleans like 'false' must never fail open to True via from_mapping or load_lease_dataset."""
        raw_payload = json.loads(PILOT_LEASE_DATASET_PATH.read_text(encoding="utf-8"))

        # 1. Candidate zoning_commercial_permitted="false" rejected via from_mapping
        bad_candidate = dict(raw_payload["candidate_sites"][0])
        bad_candidate["zoning_commercial_permitted"] = "false"
        with pytest.raises(ValueError, match="zoning_commercial_permitted"):
            CandidateSiteLeaseTerms.from_mapping(bad_candidate)

        # 2. Store boolean flags rejected when given string/non-bool values
        for flag_field in (
            "break_clause_allowed",
            "renewal_option_flag",
            "alteration_permitted",
            "is_simulated",
        ):
            for bad_value in ("false", "no", "0", 1, 0, None):
                bad_store = dict(raw_payload["existing_stores"][0])
                bad_store[flag_field] = bad_value
                with pytest.raises(ValueError, match=flag_field):
                    StoreLeaseContract.from_mapping(bad_store)

        # 3. NetPlanConstraints.from_mapping rejects string boolean
        with pytest.raises(ValueError, match="enforce_lease_admissibility"):
            NetPlanConstraints.from_mapping(
                {"max_budget": 100_000.0, "enforce_lease_admissibility": "false"}
            )

        # 4. Production ingestion path: load_lease_dataset & NetPlanService.load_lease_dataset reject fail-closed
        bad_dataset = json.loads(PILOT_LEASE_DATASET_PATH.read_text(encoding="utf-8"))
        bad_dataset["candidate_sites"][0]["zoning_commercial_permitted"] = "false"
        bad_file = tmp_path / "bad_bool_leases.json"
        bad_file.write_text(json.dumps(bad_dataset), encoding="utf-8")

        with pytest.raises(ValueError, match="zoning_commercial_permitted"):
            load_lease_dataset(bad_file)

        db_path = tmp_path / "r4_ingest.sqlite3"
        engine = SqliteEngine(db_path)
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(repository=repo, runtime_mode="dev")
        with pytest.raises(ValueError, match="zoning_commercial_permitted"):
            service.load_lease_dataset("tenant-r4", bad_file)
        assert repo.list_store_leases("tenant-r4") == []
        assert repo.list_candidate_lease_terms("tenant-r4") == []
        engine.close()

    def test_r5_budget_infeasibility_attributes_base_capex_vs_true_lease_surcharge(
        self,
    ) -> None:
        """R5: zero-surcharge CapEx overrun reports max_budget; true lease surcharge reports lease penalty."""
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        zero_deposit_site = dataset.candidates_by_id["CND-TXG-CENTRAL-02"]
        assert zero_deposit_site.security_deposit == 0.0

        # 1. Exact Codex repro: zero-deposit candidate, open_cost=100, min OPEN=1, budget=50 -> max_budget
        zero_surcharge_options = build_scenario_options(
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TXG-CENTRAL-02",
                    expected_gross_margin=500.0,
                    open_cost=100.0,
                    risk_score=0.1,
                    source_snapshot_ids=("cand-txg-02",),
                ),
            ),
            candidate_leases={"CND-TXG-CENTRAL-02": zero_deposit_site},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        constraints_50 = NetPlanConstraints(
            max_budget=50.0,
            min_action_counts={NetworkAction.OPEN: 1},
            enforce_lease_admissibility=True,
        )
        mip_base, cpsat_base, _ = _solve_both(zero_surcharge_options, constraints_50)
        _assert_dual_solver_parity(mip_base, cpsat_base)
        assert mip_base.solver_status == STATUS_INFEASIBLE
        diag_codes_base = [d.violated_constraint for d in mip_base.diagnostics]
        assert "max_budget" in diag_codes_base
        assert "DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY" not in diag_codes_base

        # 2. Mixed portfolio with an unrelated high-penalty store EXIT still reports max_budget
        mixed_options = build_scenario_options(
            existing_stores=(
                ExistingStoreInput(
                    store_id="STR-NTPC-004",
                    baseline_gross_margin=100.0,
                    source_snapshot_ids=("store-ntpc-004",),
                ),
            ),
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TXG-CENTRAL-02",
                    expected_gross_margin=500.0,
                    open_cost=100.0,
                    risk_score=0.1,
                    source_snapshot_ids=("cand-txg-02",),
                ),
            ),
            store_leases={"STR-NTPC-004": dataset.stores_by_id["STR-NTPC-004"]},
            candidate_leases={"CND-TXG-CENTRAL-02": zero_deposit_site},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        mip_mixed, cpsat_mixed, _ = _solve_both(mixed_options, constraints_50)
        _assert_dual_solver_parity(mip_mixed, cpsat_mixed)
        assert mip_mixed.solver_status == STATUS_INFEASIBLE
        diag_codes_mixed = [d.violated_constraint for d in mip_mixed.diagnostics]
        assert "max_budget" in diag_codes_mixed
        assert "DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY" not in diag_codes_mixed

        # 3. Counterfactual: base open_cost=40 (<= budget 50) + deposit=30 (total 70 > 50) -> lease penalty diag
        deposit_site = replace(zero_deposit_site, security_deposit=30.0)
        surcharge_options = build_scenario_options(
            candidate_sites=(
                CandidateSiteInput(
                    candidate_site_id="CND-TXG-CENTRAL-02",
                    expected_gross_margin=500.0,
                    open_cost=40.0,
                    risk_score=0.1,
                    source_snapshot_ids=("cand-txg-02",),
                ),
            ),
            candidate_leases={"CND-TXG-CENTRAL-02": deposit_site},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        mip_lease, cpsat_lease, _ = _solve_both(surcharge_options, constraints_50)
        _assert_dual_solver_parity(mip_lease, cpsat_lease)
        assert mip_lease.solver_status == STATUS_INFEASIBLE
        diag_codes_lease = [d.violated_constraint for d in mip_lease.diagnostics]
        assert "DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY" in diag_codes_lease
        assert "max_budget" not in diag_codes_lease


class TestReviewRegressionsR6ToR10:
    """Second-round review findings (R6-R10). All lease inputs are SIMULATED pilot data."""

    @staticmethod
    def _tpe_store(**overrides) -> ExistingStoreInput:
        values = {
            "store_id": "STR-TPE-001",
            "baseline_gross_margin": 1_000.0,
            "improve_gross_margin_uplift": 50.0,
            "improve_cost": 7_000.0,
            "move_gross_margin_uplift": 300.0,
            "move_cost": 50_000.0,
            "exit_cost": 5_000.0,
            "source_snapshot_ids": ("store-tpe-001",),
            "move_destination_site_id": "CND-TPE-NORTH-01",
        }
        values.update(overrides)
        return ExistingStoreInput(**values)

    @staticmethod
    def _north_site() -> CandidateSiteInput:
        return CandidateSiteInput(
            candidate_site_id="CND-TPE-NORTH-01",
            expected_gross_margin=300.0,
            open_cost=150_000.0,
            risk_score=0.2,
            source_snapshot_ids=("cand-tpe-north-01",),
        )

    @staticmethod
    def _exit_option(scenario: NetPlanScenario) -> ActionOption:
        return next(
            option
            for option in scenario.options_by_entity["STR-TPE-001"]
            if option.action is NetworkAction.EXIT
        )

    def test_r6_lease_toggle_restores_original_costs_service_durable_and_http(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R6: enable->disable lease enforcement restores every pre-lease option cost exactly."""
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        tenant_id = "tenant-r6"
        engine = SqliteEngine(tmp_path / "r6_toggle.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(repository=repo, runtime_mode="dev")
        service.load_lease_dataset(tenant_id, PILOT_LEASE_DATASET_PATH)

        off = NetPlanConstraints(max_budget=100.0, min_action_counts={NetworkAction.EXIT: 1})
        on = replace(off, enforce_lease_admissibility=True)

        # Exact reviewer repro: exit_cost=5000, budget=100, min EXIT=1.
        scenario = service.create_scenario(
            tenant_id=tenant_id,
            scenario_name="R6 toggle",
            planning_horizon=HORIZON,
            constraints=off,
            existing_stores=(self._tpe_store(),),
            candidate_sites=(self._north_site(),),
            correlation_id="corr-r6",
        )
        original_options = scenario.options_by_entity
        assert self._exit_option(scenario).budget_cost == 5_000.0
        assert service.solve(scenario.scenario_id).result.solver_status == STATUS_INFEASIBLE

        enabled = service.update_scenario(scenario.scenario_id, constraints=on)
        exit_on = self._exit_option(enabled)
        assert exit_on.budget_cost == 390_000.0  # simulated penalty 240000 + restoration 150000
        assert exit_on.lease_admissibility is not None
        assert exit_on.lease_admissibility.base_budget_cost == 5_000.0
        # Every evaluated option records the exact pre-lease cost it replaced.
        for entity_id, options in enabled.options_by_entity.items():
            for before, after in zip(original_options[entity_id], options, strict=True):
                assert after.lease_admissibility is not None
                assert after.lease_admissibility.base_budget_cost == before.budget_cost

        # Durable roundtrip keeps base_budget_cost on the persisted evaluation.
        reread = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            scenario.scenario_id
        )
        assert reread is not None
        assert self._exit_option(reread).lease_admissibility.base_budget_cost == 5_000.0

        # Toggle twice: costs never drift (5000 -> 390000 -> 5000 -> 390000 -> 5000).
        for _ in range(2):
            disabled = service.update_scenario(scenario.scenario_id, constraints=off)
            assert disabled.options_by_entity == original_options
            assert self._exit_option(disabled).budget_cost == 5_000.0
            assert service.solve(scenario.scenario_id).result.solver_status == STATUS_INFEASIBLE
            re_enabled = service.update_scenario(scenario.scenario_id, constraints=on)
            assert self._exit_option(re_enabled).budget_cost == 390_000.0
        disabled = service.update_scenario(scenario.scenario_id, constraints=off)
        reread = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            scenario.scenario_id
        )
        assert reread is not None
        assert reread.options_by_entity == original_options
        assert self._exit_option(reread).budget_cost == 5_000.0

        # HTTP PUT toggle on the same durable repository.
        client = TestClient(
            create_app(netplan_repository=repo),
            headers=auth_headers(Role.EXECUTIVE),
        )
        create_resp = client.post(
            "/api/v1/netplan/scenarios",
            json={
                "tenant_id": tenant_id,
                "scenario_name": "R6 HTTP toggle",
                "planning_horizon": HORIZON,
                "constraints": {"max_budget": 100.0, "min_action_counts": {"EXIT": 1}},
                "existing_stores": [
                    {
                        "store_id": "STR-TPE-001",
                        "baseline_gross_margin": 1_000.0,
                        "exit_cost": 5_000.0,
                        "source_snapshot_ids": ["store-tpe-001"],
                    }
                ],
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        api_id = create_resp.json()["scenario_id"]

        def _http_exit(payload: dict) -> dict:
            return next(
                opt
                for opt in payload["options_by_entity"]["STR-TPE-001"]
                if opt["action"] == "EXIT"
            )

        put_on = client.put(
            f"/api/v1/netplan/scenarios/{api_id}",
            json={
                "constraints": {
                    "max_budget": 100.0,
                    "min_action_counts": {"EXIT": 1},
                    "enforce_lease_admissibility": True,
                }
            },
        )
        assert put_on.status_code == 200, put_on.text
        assert _http_exit(put_on.json())["budget_cost"] == 390_000.0
        assert _http_exit(put_on.json())["lease_admissibility"]["base_budget_cost"] == 5_000.0

        put_off = client.put(
            f"/api/v1/netplan/scenarios/{api_id}",
            json={"constraints": {"max_budget": 100.0, "min_action_counts": {"EXIT": 1}}},
        )
        assert put_off.status_code == 200, put_off.text
        http_exit_off = _http_exit(put_off.json())
        assert http_exit_off["budget_cost"] == 5_000.0
        assert "lease_admissibility" not in http_exit_off
        solve_off = client.post(f"/api/v1/netplan/scenarios/{api_id}/solve", json={})
        assert solve_off.status_code == 200, solve_off.text
        assert solve_off.json()["result"]["solver_status"] == STATUS_INFEASIBLE
        engine.close()

    def test_r6_strip_refuses_to_invent_cost_when_base_was_not_recorded(self) -> None:
        """R6: a lease evaluation without base_budget_cost cannot be stripped to a guessed 0.0."""
        from modules.netplan.domain.planning import strip_lease_admissibility_from_options

        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        options = build_scenario_options(
            existing_stores=(self._tpe_store(),),
            store_leases={"STR-TPE-001": dataset.stores_by_id["STR-TPE-001"]},
            planning_horizon=HORIZON,
            enforce_lease_admissibility=True,
        )
        exit_option = next(o for o in options["STR-TPE-001"] if o.action is NetworkAction.EXIT)
        legacy = replace(
            exit_option,
            lease_admissibility=replace(exit_option.lease_admissibility, base_budget_cost=None),
        )
        with pytest.raises(ValueError, match="base_budget_cost"):
            strip_lease_admissibility_from_options({"STR-TPE-001": (legacy,)})
        # A rejected evaluation never changed the cost, so it strips without a base:
        # MOVE has no destination lease here and is refused UNMEASURED.
        rejected = next(o for o in options["STR-TPE-001"] if o.action is NetworkAction.MOVE)
        assert rejected.lease_admissibility.adjusted_budget_cost is None
        stripped = strip_lease_admissibility_from_options(
            {
                "STR-TPE-001": (
                    replace(
                        rejected,
                        lease_admissibility=replace(
                            rejected.lease_admissibility, base_budget_cost=None
                        ),
                    ),
                )
            }
        )
        assert stripped["STR-TPE-001"][0].budget_cost == 50_000.0
        assert stripped["STR-TPE-001"][0].lease_admissibility is None

    def test_r7_dataset_simulated_flag_survives_typed_json_and_sql_paths(
        self,
        tmp_path: Path,
    ) -> None:
        """R7: a dataset declared SIMULATED can never read back as authoritative evidence."""
        from modules.netplan import LeaseDataset, parse_lease_dataset

        raw = json.loads(PILOT_LEASE_DATASET_PATH.read_text(encoding="utf-8"))
        real_looking_store = {
            **raw["existing_stores"][0],
            "source_system": "MANUAL_VERIFIED_EXPORT",
            "is_simulated": False,
        }
        real_looking_site = {
            **raw["candidate_sites"][0],
            "source_feed_id": "PARTNER_FEED_EXPANSION",
            "is_simulated": False,
        }
        store_row = StoreLeaseContract.from_mapping(real_looking_store)
        site_row = CandidateSiteLeaseTerms.from_mapping(real_looking_site)
        assert not store_row.effective_is_simulated
        assert not site_row.effective_is_simulated

        # 1. Typed dataset: the dataset flag is carried onto every row.
        typed = LeaseDataset(
            existing_stores=(store_row,),
            candidate_sites=(site_row,),
            dataset_id="R7-TYPED",
            is_simulated=True,
        )
        assert all(row.effective_is_simulated for row in typed.existing_stores)
        assert all(row.effective_is_simulated for row in typed.candidate_sites)

        # 2. JSON: an explicit row false inside a simulated dataset is a conflict -> refused.
        conflicting = {
            "metadata": {"dataset_id": "R7-JSON", "is_simulated": True},
            "existing_stores": [real_looking_store],
            "candidate_sites": [],
        }
        with pytest.raises(ValueError, match="cannot carry authoritative rows"):
            parse_lease_dataset(conflicting)
        conflict_path = tmp_path / "r7_conflict.json"
        conflict_path.write_text(json.dumps(conflicting), encoding="utf-8")
        with pytest.raises(ValueError, match="cannot carry authoritative rows"):
            load_lease_dataset(conflict_path)
        # JSON rows that omit the flag inherit the dataset flag.
        inherited = parse_lease_dataset(
            {
                "metadata": {"dataset_id": "R7-JSON", "is_simulated": True},
                "existing_stores": [
                    {k: v for k, v in real_looking_store.items() if k != "is_simulated"}
                ],
                "candidate_sites": [
                    {k: v for k, v in real_looking_site.items() if k != "is_simulated"}
                ],
            }
        )
        assert inherited.existing_stores[0].effective_is_simulated
        assert inherited.candidate_sites[0].effective_is_simulated

        # 3. SQL readback through the production service path, then solve metadata.
        engine = SqliteEngine(tmp_path / "r7_sql.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(repository=repo, runtime_mode="dev")
        tenant_id = "tenant-r7"
        with pytest.raises(ValueError, match="cannot carry authoritative rows"):
            service.load_lease_dataset(tenant_id, conflict_path)
        assert repo.list_store_leases(tenant_id) == []

        service.load_lease_dataset(tenant_id, typed)
        persisted_store = repo.get_store_lease(tenant_id, "STR-TPE-001")
        persisted_site = repo.get_candidate_lease_terms(tenant_id, "CND-TPE-NORTH-01")
        assert persisted_store is not None and persisted_store.effective_is_simulated
        assert persisted_site is not None and persisted_site.effective_is_simulated

        cpsat_service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        for label, svc in (("mip", service), ("cpsat", cpsat_service)):
            scenario = svc.create_scenario(
                tenant_id=tenant_id,
                scenario_name=f"R7 {label}",
                planning_horizon=HORIZON,
                constraints=NetPlanConstraints(
                    max_budget=2_000_000.0, enforce_lease_admissibility=True
                ),
                existing_stores=(self._tpe_store(),),
                candidate_sites=(self._north_site(),),
                correlation_id=f"corr-r7-{label}",
            )
            solve = svc.solve(scenario.scenario_id)
            lease_meta = solve.execution_metadata["lease_admissibility"]
            assert lease_meta["simulated_data_only"] is True, label
            assert lease_meta["data_provenance"] == "SIMULATED_ONLY", label
            assert "SIMULATED" in lease_meta["validation_notice"], label
        engine.close()

    def test_r7_provenance_without_lease_records_is_not_authoritative(self) -> None:
        """No lease rows at all must not be labelled AUTHORITATIVE evidence."""
        from modules.netplan.application.production import _build_lease_provenance_metadata

        options = build_scenario_options(
            existing_stores=(self._tpe_store(),),
            store_leases={},
            candidate_leases={},
            planning_horizon=HORIZON,
            enforce_lease_admissibility=True,
        )
        meta = _build_lease_provenance_metadata(
            _scenario(
                options,
                NetPlanConstraints(max_budget=1.0, enforce_lease_admissibility=True),
            )
        )
        assert meta is not None
        assert meta["simulated_data_only"] is False
        assert meta["data_provenance"] == "NO_LEASE_RECORDS"

    def test_r8_lease_crud_and_ingestion_refuse_cross_tenant_scope(
        self,
        tmp_path: Path,
    ) -> None:
        """R8: a repository bound to tenant A cannot read or write tenant B lease rows."""
        from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
        from shared.infrastructure.persistence.repositories import TenantScopeRequiredError

        engine = SqliteEngine(tmp_path / "r8_scope.sqlite3")
        base_store = SqliteDocumentStore(engine)
        repo_a = DurableNetPlanRepository(TenantScopedDocumentStore(base_store, "tenant-A"))
        unscoped = DurableNetPlanRepository(base_store)
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        contract = dataset.stores_by_id["STR-TPE-001"]
        terms = dataset.candidates_by_id["CND-TPE-NORTH-01"]

        cross_calls = (
            lambda: repo_a.save_store_lease("tenant-B", contract),
            lambda: repo_a.get_store_lease("tenant-B", "STR-TPE-001"),
            lambda: repo_a.list_store_leases("tenant-B"),
            lambda: repo_a.save_candidate_lease_terms("tenant-B", terms),
            lambda: repo_a.get_candidate_lease_terms("tenant-B", "CND-TPE-NORTH-01"),
            lambda: repo_a.list_candidate_lease_terms("tenant-B"),
        )
        for call in cross_calls:
            with pytest.raises(PermissionError, match="TENANT_SCOPE_DENIED"):
                call()

        service_a = NetPlanService(repository=repo_a, runtime_mode="dev")
        with pytest.raises(PermissionError, match="TENANT_SCOPE_DENIED"):
            service_a.load_lease_dataset("tenant-B", PILOT_LEASE_DATASET_PATH)
        assert unscoped.list_store_leases("tenant-B") == []
        assert unscoped.list_candidate_lease_terms("tenant-B") == []
        assert unscoped.list_store_leases("tenant-A") == []

        # A blank tenant is never a wildcard, scoped or not.
        for repo in (repo_a, unscoped):
            with pytest.raises(TenantScopeRequiredError):
                repo.list_store_leases("  ")
            with pytest.raises(TenantScopeRequiredError):
                repo.save_candidate_lease_terms("", terms)

        # The bound tenant itself still works end to end.
        service_a.load_lease_dataset("tenant-A", PILOT_LEASE_DATASET_PATH)
        assert len(repo_a.list_store_leases("tenant-A")) == len(dataset.existing_stores)
        assert len(repo_a.list_candidate_lease_terms("tenant-A")) == len(dataset.candidate_sites)
        assert repo_a.get_store_lease("tenant-A", "STR-TPE-001") == contract
        assert unscoped.list_store_leases("tenant-B") == []
        engine.close()

    def test_r9_move_checks_handover_window_not_source_exit_against_available_to(
        self,
        tmp_path: Path,
    ) -> None:
        """R9: available_to bounds destination handover; source exit is bounded only by overlap."""
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        source = dataset.stores_by_id["STR-TPE-001"]
        north = dataset.candidates_by_id["CND-TPE-NORTH-01"]
        checker = LeaseAdmissibilityChecker()

        # Reviewer repro: available_to=2026-11-30 < source exit 2026-12-30; handover 11-15, overlap 45.
        short_listing = replace(north, available_to=date(2026, 11, 30))
        move = checker.evaluate_move(
            source,
            short_listing,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        assert move.is_admissible, move.reason
        assert move.overlap_window_days == 45
        assert "handover=2026-11-15" in move.reason
        assert "exit=2026-12-30" in move.reason

        # Counterfactual: listing withdrawn before evaluation date -> refused on the destination window.
        withdrawn = replace(
            north,
            available_from=date(2026, 9, 1),
            available_to=date(2026, 9, 30),
        )
        refused = checker.evaluate_move(
            source, withdrawn, evaluation_date=EVAL_DATE, horizon_end=HORIZON_END
        )
        assert not refused.is_admissible
        assert refused.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert "available_to" in refused.reason

        # Handover cannot precede the evaluation date: available_from 09-01 hands over on 10-01,
        # so overlap is 90 days (not 120) and fits a 100-day cap.
        early = replace(north, available_from=date(2026, 9, 1), available_to=None)
        early_eval = checker.evaluate_move(
            source,
            early,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            max_overlap_days=100,
        )
        assert early_eval.is_admissible, early_eval.reason
        assert early_eval.overlap_window_days == 90

        # Dual solver, production service path (load -> create -> MIP and CP-SAT).
        engine = SqliteEngine(tmp_path / "r9_move.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        tenant_id = "tenant-r9"
        mip_service = NetPlanService(repository=repo, runtime_mode="dev")
        cpsat_service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        from modules.netplan import LeaseDataset

        mip_service.load_lease_dataset(
            tenant_id,
            LeaseDataset(
                existing_stores=dataset.existing_stores,
                candidate_sites=tuple(
                    short_listing if site.candidate_site_id == "CND-TPE-NORTH-01" else site
                    for site in dataset.candidate_sites
                ),
                dataset_id="R9-SHORT-LISTING",
                is_simulated=True,
            ),
        )
        constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            min_action_counts={NetworkAction.MOVE: 1},
            enforce_lease_admissibility=True,
        )
        results = []
        for label, svc in (("mip", mip_service), ("cpsat", cpsat_service)):
            scenario = svc.create_scenario(
                tenant_id=tenant_id,
                scenario_name=f"R9 {label}",
                planning_horizon=HORIZON,
                constraints=constraints,
                existing_stores=(self._tpe_store(),),
                correlation_id=f"corr-r9-{label}",
            )
            solve = svc.solve(scenario.scenario_id)
            assert solve.result.solver_status == STATUS_OPTIMAL, label
            selected = {(a.entity_id, a.action) for a in solve.result.selected_actions}
            assert ("STR-TPE-001", NetworkAction.MOVE) in selected, label
            results.append(solve.result)
        assert results[0].budget_usage == pytest.approx(results[1].budget_usage, abs=0.01)
        # 50000 base + 240000 penalty + 150000 restoration + 405000 deposit; overlap within grace.
        assert results[0].budget_usage == pytest.approx(845_000.0, abs=0.01)
        engine.close()

    @pytest.mark.parametrize("engine_kind", ["mip", "cpsat"])
    def test_r10_operator_plan_rows_disclose_simulated_lease_data(
        self, engine_kind: str, tmp_path: Path
    ) -> None:
        """R10: the Operator projection carries SIMULATED-only disclosure on every plan row."""
        from modules.avm.domain.valuation import ValuationCase, ValuationInput
        from modules.avm.infrastructure.repositories import InMemoryAVMRepository
        from modules.opsboard.application.network_rebalance import NetworkRebalanceService

        tenant_id = "tenant-test"
        engine = SqliteEngine(tmp_path / f"r10_{engine_kind}.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        executor = NetPlanProductionExecutor() if engine_kind == "cpsat" else None
        runtime_mode = "production" if engine_kind == "cpsat" else None
        planning = NetPlanService(
            repository=repo, production_executor=executor, runtime_mode=runtime_mode or "dev"
        )
        planning.load_lease_dataset(tenant_id, PILOT_LEASE_DATASET_PATH)
        planning.create_scenario(
            tenant_id=tenant_id,
            scenario_name="R10 lease plan",
            planning_horizon=HORIZON,
            constraints=NetPlanConstraints(
                max_budget=2_000_000.0, enforce_lease_admissibility=True
            ),
            existing_stores=(self._tpe_store(move_destination_site_id=None),),
            correlation_id="corr-r10",
        )
        avm_repo = InMemoryAVMRepository()
        avm_repo.save_case(
            ValuationCase.create(
                ValuationInput(
                    store_id="STR-TPE-001",
                    gm_ttm=100_000.0,
                    forecast_gm_next_12m=120_000.0,
                    asset_book_value=500_000.0,
                    equipment_fair_value=300_000.0,
                ),
                created_by="test-op",
                correlation_id="corr-r10-avm",
            )
        )
        service = NetworkRebalanceService(
            avm_repository=avm_repo,
            netplan_repository=repo,
            netplan_production_executor=executor,
            runtime_mode=runtime_mode,
            tenant_id=tenant_id,
            require_canonical=True,
        )
        service._store("STR-TPE-001")["status"] = "avmready"
        response = service.solve_netplan(
            store_id="STR-TPE-001",
            actor_role_id="expansionManager",
            actor_name="Test Operator",
            idempotency_key=None,
            correlation_id="corr-r10-solve",
        )
        rows = response["store"]["netPlanScenarios"]
        assert len(rows) >= 2, "expected the system recommendation and at least one alternative"
        for row in rows:
            disclosure = row["leaseDataProvenance"]
            assert disclosure["simulatedDataOnly"] is True, row["id"]
            assert disclosure["dataProvenance"] == "SIMULATED_ONLY"
            assert "SIMULATED" in disclosure["validationNotice"]
            assert "not real-data or live validation" in disclosure["validationNotice"]
            assert "SNAP-SIM-LEASE-20261201-01" in disclosure["evidenceSnapshotIds"]
            assert "LEASE" in row["modelledConstraintClasses"]
        engine.close()

    def test_r10_operator_plan_rows_without_lease_constraint_carry_no_disclosure(self) -> None:
        from modules.opsboard.application.network_rebalance import _lease_data_disclosure

        assert _lease_data_disclosure({}) is None
        assert _lease_data_disclosure(None) is None
        assert _lease_data_disclosure({"mode": "production_oss"}) is None


class TestReviewRegressionR11SharedSnapshotLineage:
    """R11: disabling lease enforcement must not delete source lineage the option
    already carried when the lease snapshot shares its id. All inputs SIMULATED."""

    TENANT = "tenant-r11-lineage"
    SHARED = "SNAP-SIM-LEASE-20261201-01"
    LEASE_B = "SNAP-SIM-LEASE-R11-B"

    @classmethod
    def _store(cls) -> ExistingStoreInput:
        return ExistingStoreInput(
            store_id="STR-TPE-001",
            baseline_gross_margin=100_000.0,
            source_snapshot_ids=(cls.SHARED,),
        )

    @staticmethod
    def _lineage(scenario: NetPlanScenario) -> dict[str, tuple[str, ...]]:
        return {
            option.action.value: option.source_snapshot_ids
            for option in scenario.options_by_entity["STR-TPE-001"]
        }

    def test_r11_toggle_with_shared_snapshot_keeps_lineage_service_durable_production(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / "r11_lineage.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        dataset = service.load_lease_dataset(self.TENANT, PILOT_LEASE_DATASET_PATH)
        assert dataset.stores_by_id["STR-TPE-001"].source_snapshot_id == self.SHARED

        off = NetPlanConstraints(
            max_budget=2_000_000.0, min_action_counts={NetworkAction.KEEP: 1}
        )
        on = replace(off, enforce_lease_admissibility=True)
        scenario = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name="R11 shared lineage",
            planning_horizon=HORIZON,
            constraints=off,
            existing_stores=(self._store(),),
            correlation_id="corr-r11",
        )
        original_options = scenario.options_by_entity
        original_lineage = self._lineage(scenario)
        assert set(original_lineage) == {"KEEP", "IMPROVE", "MOVE", "EXIT"}
        assert all(snaps == (self.SHARED,) for snaps in original_lineage.values())
        baseline = service.solve(scenario.scenario_id, alternative_limit=0)
        assert baseline.result.solver_status == STATUS_OPTIMAL

        for _ in range(2):
            enabled = service.update_scenario(scenario.scenario_id, constraints=on)
            for option in enabled.options_by_entity["STR-TPE-001"]:
                assert option.lease_admissibility is not None
                assert option.lease_admissibility.base_source_snapshot_ids == (self.SHARED,)
                assert self.SHARED in option.source_snapshot_ids
            reread_on = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
                scenario.scenario_id
            )
            assert reread_on is not None
            assert reread_on.options_by_entity == enabled.options_by_entity

            disabled = service.update_scenario(scenario.scenario_id, constraints=off)
            assert disabled.options_by_entity == original_options
            assert self._lineage(disabled) == original_lineage
            reread_off = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
                scenario.scenario_id
            )
            assert reread_off is not None
            assert reread_off.options_by_entity == original_options
            # The production lineage guard stays in force and is satisfied.
            solved = service.solve(scenario.scenario_id, alternative_limit=0)
            assert solved.result.solver_status == STATUS_OPTIMAL
        engine.close()

    def test_r11_lease_snapshot_a_to_b_keeps_original_a_lineage(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / "r11_a_to_b.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        dataset = service.load_lease_dataset(self.TENANT, PILOT_LEASE_DATASET_PATH)
        off = NetPlanConstraints(
            max_budget=2_000_000.0, min_action_counts={NetworkAction.KEEP: 1}
        )
        on = replace(off, enforce_lease_admissibility=True)
        scenario = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name="R11 A to B",
            planning_horizon=HORIZON,
            constraints=on,
            existing_stores=(self._store(),),
            correlation_id="corr-r11-ab",
        )
        keep_a = next(
            o for o in scenario.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.KEEP
        )
        assert keep_a.source_snapshot_ids == (self.SHARED,)

        # The lease record is re-exported under snapshot B through the same ingestion path.
        lease_b = replace(dataset.stores_by_id["STR-TPE-001"], source_snapshot_id=self.LEASE_B)
        repo.save_store_lease(self.TENANT, lease_b)
        updated = service.update_scenario(
            scenario.scenario_id,
            constraints=on,
            store_leases={"STR-TPE-001": lease_b},
        )
        for option in updated.options_by_entity["STR-TPE-001"]:
            # Original data source A stays; the stale lease evaluation is replaced by B.
            assert option.source_snapshot_ids[:2] == (self.SHARED, self.LEASE_B)
            assert option.lease_admissibility is not None
            assert option.lease_admissibility.base_source_snapshot_ids == (self.SHARED,)
            assert self.LEASE_B in option.lease_admissibility.evidence_snapshot_id

        disabled = service.update_scenario(scenario.scenario_id, constraints=off)
        for option in disabled.options_by_entity["STR-TPE-001"]:
            assert option.source_snapshot_ids == (self.SHARED,)
            assert option.lease_admissibility is None
        reread = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            scenario.scenario_id
        )
        assert reread is not None
        assert reread.options_by_entity == disabled.options_by_entity
        assert service.solve(scenario.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_OPTIMAL
        )
        engine.close()

    def test_r11_http_toggle_with_shared_snapshot_keeps_lineage(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / "r11_http.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        NetPlanService(repository=repo, runtime_mode="dev").load_lease_dataset(
            self.TENANT, PILOT_LEASE_DATASET_PATH
        )
        client = TestClient(
            create_app(netplan_repository=repo),
            headers=auth_headers(Role.EXECUTIVE),
        )
        base_constraints = {"max_budget": 2_000_000.0, "min_action_counts": {"KEEP": 1}}
        created = client.post(
            "/api/v1/netplan/scenarios",
            json={
                "tenant_id": self.TENANT,
                "scenario_name": "R11 HTTP lineage",
                "planning_horizon": HORIZON,
                "constraints": base_constraints,
                "existing_stores": [
                    {
                        "store_id": "STR-TPE-001",
                        "baseline_gross_margin": 100_000.0,
                        "source_snapshot_ids": [self.SHARED],
                    }
                ],
            },
        )
        assert created.status_code == 201, created.text
        api_id = created.json()["scenario_id"]

        def _lineage(payload: dict) -> dict[str, list[str]]:
            return {
                opt["action"]: opt["source_snapshot_ids"]
                for opt in payload["options_by_entity"]["STR-TPE-001"]
            }

        original = _lineage(created.json())
        assert all(snaps == [self.SHARED] for snaps in original.values())
        put_on = client.put(
            f"/api/v1/netplan/scenarios/{api_id}",
            json={"constraints": {**base_constraints, "enforce_lease_admissibility": True}},
        )
        assert put_on.status_code == 200, put_on.text
        for opt in put_on.json()["options_by_entity"]["STR-TPE-001"]:
            assert opt["lease_admissibility"]["base_source_snapshot_ids"] == [self.SHARED]
        put_off = client.put(
            f"/api/v1/netplan/scenarios/{api_id}",
            json={"constraints": base_constraints},
        )
        assert put_off.status_code == 200, put_off.text
        assert _lineage(put_off.json()) == original
        solve_off = client.post(f"/api/v1/netplan/scenarios/{api_id}/solve", json={})
        assert solve_off.status_code == 200, solve_off.text
        assert solve_off.json()["result"]["solver_status"] == STATUS_OPTIMAL
        engine.close()

    def test_r11_legacy_evaluation_without_base_lineage_never_drops_snapshots(self) -> None:
        from modules.netplan.domain.planning import strip_lease_admissibility_from_options

        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        options = build_scenario_options(
            existing_stores=(self._store(),),
            store_leases={"STR-TPE-001": dataset.stores_by_id["STR-TPE-001"]},
            planning_horizon=HORIZON,
            enforce_lease_admissibility=True,
        )
        keep = next(o for o in options["STR-TPE-001"] if o.action is NetworkAction.KEEP)
        legacy = replace(
            keep,
            lease_admissibility=replace(keep.lease_admissibility, base_source_snapshot_ids=None),
        )
        stripped = strip_lease_admissibility_from_options({"STR-TPE-001": (legacy,)})
        assert stripped["STR-TPE-001"][0].source_snapshot_ids == (self.SHARED,)
        assert stripped["STR-TPE-001"][0].lease_admissibility is None


class TestReviewRegressionR12EvaluationDatePersistence:
    """R12: an explicit evaluation_date must persist on NetPlanScenario across durable
    roundtrips and partial-entity/constraint/horizon updates instead of silently
    falling back to horizon_start. All inputs SIMULATED."""

    TENANT = "tenant-r12-eval-date"
    EVAL_NOV_1 = date(2026, 11, 1)

    @staticmethod
    def _candidate() -> CandidateSiteInput:
        return CandidateSiteInput(
            candidate_site_id="CND-TPE-NORTH-01",
            expected_gross_margin=260_000.0,
            open_cost=150_000.0,
            risk_score=0.2,
            source_snapshot_ids=("snap-r12-cand",),
        )

    @staticmethod
    def _store() -> ExistingStoreInput:
        return ExistingStoreInput(
            store_id="STR-TPE-001",
            baseline_gross_margin=100_000.0,
            source_snapshot_ids=("snap-r12-store",),
        )

    @pytest.mark.parametrize("engine_kind", ["mip", "cpsat"])
    def test_r12_partial_entity_updates_preserve_evaluation_date_durable(
        self,
        engine_kind: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / f"r12_{engine_kind}.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = (
            NetPlanService(
                repository=repo,
                production_executor=NetPlanProductionExecutor(),
                runtime_mode="production",
            )
            if engine_kind == "cpsat"
            else NetPlanService(repository=repo, runtime_mode="dev")
        )
        service.load_lease_dataset(self.TENANT, PILOT_LEASE_DATASET_PATH)

        constraints = NetPlanConstraints(
            max_budget=1_000_000.0,
            min_action_counts={NetworkAction.OPEN: 1},
            enforce_lease_admissibility=True,
        )
        # CND-TPE-NORTH-01 signing_deadline is 2026-10-31 < evaluation_date 2026-11-01.
        created = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name=f"R12 {engine_kind}",
            planning_horizon="2026Q4",
            evaluation_date=self.EVAL_NOV_1,
            constraints=constraints,
            candidate_sites=(self._candidate(),),
            correlation_id=f"corr-r12-{engine_kind}",
        )
        assert created.evaluation_date == self.EVAL_NOV_1
        assert created.to_dict()["evaluation_date"] == "2026-11-01"
        reread_created = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            created.scenario_id
        )
        assert reread_created is not None
        assert reread_created.evaluation_date == self.EVAL_NOV_1

        solve_initial = service.solve(created.scenario_id, alternative_limit=0)
        assert solve_initial.result.solver_status == STATUS_INFEASIBLE
        open_initial = next(
            o for o in created.options_by_entity["CND-TPE-NORTH-01"] if o.action is NetworkAction.OPEN
        )
        assert open_initial.lease_admissibility is not None
        assert open_initial.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert "2026-10-31" in open_initial.lease_admissibility.reason
        assert "2026-11-01" in open_initial.lease_admissibility.reason

        # Reviewer repro: update ONLY candidate_sites without repeating evaluation_date.
        updated_cand = service.update_scenario(
            created.scenario_id,
            candidate_sites=(self._candidate(),),
        )
        assert updated_cand.evaluation_date == self.EVAL_NOV_1
        reread_cand = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            created.scenario_id
        )
        assert reread_cand is not None
        assert reread_cand.evaluation_date == self.EVAL_NOV_1
        open_after_cand = next(
            o
            for o in reread_cand.options_by_entity["CND-TPE-NORTH-01"]
            if o.action is NetworkAction.OPEN
        )
        assert open_after_cand.lease_admissibility is not None
        assert open_after_cand.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert "2026-11-01" in open_after_cand.lease_admissibility.reason
        solve_after_cand = service.solve(created.scenario_id, alternative_limit=0)
        assert solve_after_cand.result.solver_status == STATUS_INFEASIBLE

        # Partial existing_stores update without evaluation_date also keeps 2026-11-01.
        updated_store = service.update_scenario(
            created.scenario_id,
            existing_stores=(self._store(),),
        )
        assert updated_store.evaluation_date == self.EVAL_NOV_1
        open_after_store = next(
            o
            for o in updated_store.options_by_entity["CND-TPE-NORTH-01"]
            if o.action is NetworkAction.OPEN
        )
        assert open_after_store.lease_admissibility is not None
        assert open_after_store.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert service.solve(created.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )
        engine.close()

    def test_r12_lease_constraint_updates_and_http_put_preserve_evaluation_date(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / "r12_constraints_http.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        service.load_lease_dataset(self.TENANT, PILOT_LEASE_DATASET_PATH)

        off = NetPlanConstraints(
            max_budget=1_000_000.0,
            min_action_counts={NetworkAction.OPEN: 1},
            enforce_lease_admissibility=False,
        )
        on = replace(off, enforce_lease_admissibility=True)
        # Create with lease enforcement OFF and explicit evaluation_date=2026-11-01.
        scenario = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name="R12 constraint toggle",
            planning_horizon="2026Q4",
            evaluation_date=self.EVAL_NOV_1,
            constraints=off,
            candidate_sites=(self._candidate(),),
            correlation_id="corr-r12-toggle",
        )
        assert scenario.evaluation_date == self.EVAL_NOV_1

        # Enabling lease enforcement without passing evaluation_date honors persisted 2026-11-01.
        enabled = service.update_scenario(scenario.scenario_id, constraints=on)
        assert enabled.evaluation_date == self.EVAL_NOV_1
        assert service.solve(scenario.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )

        # Updating lease overlap cap preserves 2026-11-01.
        tightened = service.update_scenario(
            scenario.scenario_id,
            constraints=replace(on, max_lease_overlap_days=45),
        )
        assert tightened.evaluation_date == self.EVAL_NOV_1
        assert service.solve(scenario.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )

        # Toggling off -> on preserves 2026-11-01 across durable roundtrips.
        disabled = service.update_scenario(scenario.scenario_id, constraints=off)
        assert disabled.evaluation_date == self.EVAL_NOV_1
        re_enabled = service.update_scenario(scenario.scenario_id, constraints=on)
        assert re_enabled.evaluation_date == self.EVAL_NOV_1
        assert service.solve(scenario.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )

        # HTTP PUT updating candidate_sites (payload carries no evaluation_date) keeps 2026-11-01.
        client = TestClient(
            create_app(netplan_repository=repo),
            headers=auth_headers(Role.EXECUTIVE),
        )
        put_resp = client.put(
            f"/api/v1/netplan/scenarios/{scenario.scenario_id}",
            json={
                "candidate_sites": [
                    {
                        "candidate_site_id": "CND-TPE-NORTH-01",
                        "expected_gross_margin": 260_000.0,
                        "open_cost": 150_000.0,
                        "risk_score": 0.2,
                        "source_snapshot_ids": ["snap-r12-cand"],
                    }
                ]
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["evaluation_date"] == "2026-11-01"
        solve_resp = client.post(
            f"/api/v1/netplan/scenarios/{scenario.scenario_id}/solve",
            json={},
        )
        assert solve_resp.status_code == 200, solve_resp.text
        assert solve_resp.json()["result"]["solver_status"] == STATUS_INFEASIBLE
        engine.close()

    def test_r12_explicit_horizon_and_evaluation_date_change_semantics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        engine = SqliteEngine(tmp_path / "r12_horizon_semantics.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        service.load_lease_dataset(self.TENANT, PILOT_LEASE_DATASET_PATH)

        constraints = NetPlanConstraints(
            max_budget=1_000_000.0,
            min_action_counts={NetworkAction.OPEN: 1},
            enforce_lease_admissibility=True,
        )

        # 1. Unpinned scenario (evaluation_date=None) derives from horizon_start on horizon changes.
        unpinned = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name="R12 unpinned",
            planning_horizon="2026Q4",
            constraints=constraints,
            candidate_sites=(self._candidate(),),
            correlation_id="corr-r12-unpinned",
        )
        assert unpinned.evaluation_date is None
        assert service.solve(unpinned.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_OPTIMAL
        )
        moved_unpinned = service.update_scenario(
            unpinned.scenario_id,
            planning_horizon="2027Q1",
        )
        assert moved_unpinned.evaluation_date is None
        assert service.solve(unpinned.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )

        # 2. Pinned scenario (evaluation_date=2026-11-01): extending horizon never rewinds date.
        pinned = service.create_scenario(
            tenant_id=self.TENANT,
            scenario_name="R12 pinned",
            planning_horizon="2026Q4",
            evaluation_date=self.EVAL_NOV_1,
            constraints=constraints,
            candidate_sites=(self._candidate(),),
            correlation_id="corr-r12-pinned",
        )
        extended = service.update_scenario(
            pinned.scenario_id,
            planning_horizon="2026-10-01..2027-03-31",
        )
        assert extended.evaluation_date == self.EVAL_NOV_1
        assert service.solve(pinned.scenario_id, alternative_limit=0).result.solver_status == (
            STATUS_INFEASIBLE
        )

        # Moving to an earlier horizon whose end precedes the pinned date fails closed.
        with pytest.raises(ValueError, match="cannot be after planning_horizon end"):
            service.update_scenario(pinned.scenario_id, planning_horizon="2026Q3")
        unchanged = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            pinned.scenario_id
        )
        assert unchanged is not None
        assert unchanged.planning_horizon == "2026-10-01..2027-03-31"
        assert unchanged.evaluation_date == self.EVAL_NOV_1

        # Explicitly updating evaluation_date to 2026-10-15 replaces the pinned date and re-evaluates.
        explicit_date = service.update_scenario(
            pinned.scenario_id,
            planning_horizon="2026Q4",
            evaluation_date=date(2026, 10, 15),
        )
        assert explicit_date.evaluation_date == date(2026, 10, 15)
        reread_explicit = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            pinned.scenario_id
        )
        assert reread_explicit is not None
        assert reread_explicit.evaluation_date == date(2026, 10, 15)
        solved_explicit = service.solve(pinned.scenario_id, alternative_limit=0)
        assert solved_explicit.result.solver_status == STATUS_OPTIMAL
        assert solved_explicit.result.budget_usage == pytest.approx(555_000.0, abs=0.01)

        # Reject datetime passed where date is required.
        with pytest.raises(ValueError, match="datetime.date"):
            service.update_scenario(
                pinned.scenario_id,
                evaluation_date=datetime(2026, 10, 15, 12, 0, tzinfo=UTC),  # type: ignore[arg-type]
            )
        engine.close()


class TestReviewRegressionR13BreakClauseExitWithinHorizon:
    """R13: when natural lease expiry falls inside the planning horizon but
    break_clause_allowed=True permits an earlier exit, MOVE must use the earlier
    contractual exit date while preserving fail-closed boundaries when break is
    disallowed or exit penalty is unmeasured. All inputs SIMULATED."""

    TENANT = "tenant-r13-break-exit"

    @staticmethod
    def _store_input() -> ExistingStoreInput:
        return ExistingStoreInput(
            store_id="STR-TPE-001",
            baseline_gross_margin=100_000.0,
            move_gross_margin_uplift=120_000.0,
            move_cost=50_000.0,
            source_snapshot_ids=("snap-r13-store",),
            move_destination_site_id="CND-TPE-NORTH-01",
        )

    @staticmethod
    def _build_pair(
        *,
        expiry: date,
        break_clause_allowed: bool = True,
        break_notice_months: int = 1,
        early_termination_penalty: float | None = 240_000.0,
    ) -> tuple[StoreLeaseContract, CandidateSiteLeaseTerms]:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        source = replace(
            dataset.stores_by_id["STR-TPE-001"],
            lease_expiry_date=expiry,
            break_clause_allowed=break_clause_allowed,
            break_notice_months=break_notice_months,
            early_termination_penalty=early_termination_penalty,
        )
        dest = replace(
            dataset.candidates_by_id["CND-TPE-NORTH-01"],
            available_from=date(2026, 10, 1),
            available_to=date(2026, 10, 31),
            signing_deadline=date(2026, 10, 1),
        )
        return source, dest

    def test_r13_move_uses_early_break_clause_within_horizon_dual_solver_parity(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        source_in_horizon, dest = self._build_pair(expiry=date(2026, 12, 31))
        source_after_horizon, _ = self._build_pair(expiry=date(2027, 1, 1))

        # Direct checker parity: expiry 2026-12-31 vs 2027-01-01 share identical break rights.
        checker = LeaseAdmissibilityChecker(max_overlap_days=60)
        eval_in = checker.evaluate_move(
            source_in_horizon,
            dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        eval_after = checker.evaluate_move(
            source_after_horizon,
            dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        assert eval_in.is_admissible, eval_in.reason
        assert eval_in.overlap_window_days == 30
        assert eval_in.adjusted_budget_cost == pytest.approx(845_000.0, abs=0.01)
        assert "exit=2026-10-31" in eval_in.reason
        assert eval_in.overlap_window_days == eval_after.overlap_window_days
        assert eval_in.adjusted_budget_cost == eval_after.adjusted_budget_cost

        # Dual-solver service path (Library MIP + Production CP-SAT) with durable SQLite.
        engine = SqliteEngine(tmp_path / "r13_dual_solver.sqlite3")
        repo = DurableNetPlanRepository(SqliteDocumentStore(engine))
        mip_service = NetPlanService(repository=repo, runtime_mode="dev")
        cpsat_service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            runtime_mode="production",
        )
        mip_service.load_lease_dataset(
            self.TENANT,
            LeaseDataset(
                existing_stores=(source_in_horizon,),
                candidate_sites=(dest,),
                dataset_id="R13-IN-HORIZON-BREAK",
                is_simulated=True,
            ),
        )
        constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            min_action_counts={NetworkAction.MOVE: 1},
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )
        in_results = []
        after_results = []
        for label, svc in (("mip", mip_service), ("cpsat", cpsat_service)):
            scenario = svc.create_scenario(
                tenant_id=self.TENANT,
                scenario_name=f"R13 {label}",
                planning_horizon=HORIZON,
                evaluation_date=EVAL_DATE,
                constraints=constraints,
                existing_stores=(self._store_input(),),
                correlation_id=f"corr-r13-{label}",
            )
            solved_in = svc.solve(scenario.scenario_id, alternative_limit=0)
            assert solved_in.result.solver_status == STATUS_OPTIMAL, label
            assert solved_in.result.budget_usage == pytest.approx(845_000.0, abs=0.01)
            move_opt = next(
                o for o in scenario.options_by_entity["STR-TPE-001"] if o.action is NetworkAction.MOVE
            )
            assert move_opt.lease_admissibility is not None
            assert move_opt.lease_admissibility.overlap_window_days == 30
            in_results.append(solved_in.result)

            # Counterfactual: extending source expiry by 1 day to 2027-01-01 produces identical outcome.
            updated = svc.update_scenario(
                scenario.scenario_id,
                store_leases={"STR-TPE-001": source_after_horizon},
            )
            solved_after = svc.solve(updated.scenario_id, alternative_limit=0)
            assert solved_after.result.solver_status == STATUS_OPTIMAL, label
            assert solved_after.result.budget_usage == pytest.approx(845_000.0, abs=0.01)
            after_results.append(solved_after.result)

        _assert_dual_solver_parity(in_results[0], in_results[1])
        _assert_dual_solver_parity(after_results[0], after_results[1])
        assert in_results[0].budget_usage == pytest.approx(after_results[0].budget_usage, abs=0.01)
        engine.close()

    def test_r13_counterfactual_boundaries_no_break_and_unmeasured_penalty_dual_solver(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        checker = LeaseAdmissibilityChecker(max_overlap_days=60)
        constraints = NetPlanConstraints(
            max_budget=2_000_000.0,
            min_action_counts={NetworkAction.MOVE: 1},
            enforce_lease_admissibility=True,
            max_lease_overlap_days=60,
        )

        # 1. break_clause_allowed=False with expiry=2026-12-31 -> forced 91-day overlap -> INFEASIBLE_WINDOW.
        no_break, dest = self._build_pair(
            expiry=date(2026, 12, 31),
            break_clause_allowed=False,
        )
        no_break_eval = checker.evaluate_move(
            no_break, dest, evaluation_date=EVAL_DATE, horizon_end=HORIZON_END, base_move_cost=50_000.0
        )
        assert not no_break_eval.is_admissible
        assert no_break_eval.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        assert no_break_eval.overlap_window_days == 91
        opts_no_break = build_scenario_options(
            existing_stores=(self._store_input(),),
            store_leases={"STR-TPE-001": no_break},
            candidate_leases={"CND-TPE-NORTH-01": dest},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
            max_overlap_days=60,
        )
        mip_nb, cpsat_nb, _ = _solve_both(opts_no_break, constraints)
        _assert_dual_solver_parity(mip_nb, cpsat_nb)
        assert mip_nb.solver_status == STATUS_INFEASIBLE

        # 2. break_clause_allowed=True with unmeasured penalty=None -> fail-closed UNMEASURED.
        unmeasured, _ = self._build_pair(
            expiry=date(2026, 12, 31),
            break_clause_allowed=True,
            early_termination_penalty=None,
        )
        unmeasured_eval = checker.evaluate_move(
            unmeasured, dest, evaluation_date=EVAL_DATE, horizon_end=HORIZON_END, base_move_cost=50_000.0
        )
        assert not unmeasured_eval.is_admissible
        assert unmeasured_eval.status is LeaseAdmissibilityStatus.UNMEASURED
        opts_unmeasured = build_scenario_options(
            existing_stores=(self._store_input(),),
            store_leases={"STR-TPE-001": unmeasured},
            candidate_leases={"CND-TPE-NORTH-01": dest},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
            max_overlap_days=60,
        )
        mip_um, cpsat_um, _ = _solve_both(opts_unmeasured, constraints)
        _assert_dual_solver_parity(mip_um, cpsat_um)
        assert mip_um.solver_status == STATUS_INFEASIBLE

        # 3. Natural expiry earlier than break notice (2026-10-15 < 2026-10-31) uses natural expiry.
        early_natural, _ = self._build_pair(
            expiry=date(2026, 10, 15),
            break_clause_allowed=True,
            break_notice_months=1,
            early_termination_penalty=0.0,
        )
        early_nat_eval = checker.evaluate_move(
            early_natural,
            dest,
            evaluation_date=EVAL_DATE,
            horizon_end=HORIZON_END,
            base_move_cost=50_000.0,
        )
        assert early_nat_eval.is_admissible, early_nat_eval.reason
        assert early_nat_eval.overlap_window_days == 14
        assert "exit=2026-10-15" in early_nat_eval.reason


class TestMultiPeriodLeaseAdmissibilityAndSimulatedGuard:
    """Multi-period lease blocking + SIMULATED lease cannot masquerade as authoritative."""

    def test_multiperiod_lease_expiry_blocks_keep_and_forces_or_blocks_exit_in_both_solvers(
        self,
    ) -> None:
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        base_store = dataset.stores_by_id["STR-KHH-002"]
        # Expires end of 2026Q4 without renewal option -> KEEP inadmissible in 2027Q1.
        expiring_q4 = replace(
            base_store,
            lease_expiry_date=date(2026, 12, 31),
            renewal_option_flag=False,
            early_termination_penalty=0.0,
            restoration_cost_estimate=0.0,
        )
        checker = LeaseAdmissibilityChecker()

        def _period_store_options(contract: StoreLeaseContract) -> dict[str, tuple[ActionOption, ...]]:
            opts: list[ActionOption] = []
            for pkey in ("2026Q4", "2027Q1"):
                p_start, p_end = parse_planning_horizon(pkey)
                keep_eval = checker.evaluate_existing_store(
                    contract, NetworkAction.KEEP, evaluation_date=p_start, horizon_end=p_end
                )
                exit_eval = checker.evaluate_existing_store(
                    contract, NetworkAction.EXIT, evaluation_date=p_start, horizon_end=p_end
                )
                opts.extend(
                    (
                        ActionOption(
                            entity_id=contract.store_id,
                            action=NetworkAction.KEEP,
                            expected_gross_margin=100_000.0,
                            budget_cost=(
                                keep_eval.adjusted_budget_cost
                                if keep_eval.adjusted_budget_cost is not None
                                else 0.0
                            ),
                            risk_score=0.1,
                            period_key=pkey,
                            source_snapshot_ids=("snap-khh-mp",),
                            lease_admissibility=keep_eval,
                        ),
                        ActionOption(
                            entity_id=contract.store_id,
                            action=NetworkAction.EXIT,
                            expected_gross_margin=0.0,
                            budget_cost=(
                                exit_eval.adjusted_budget_cost
                                if exit_eval.adjusted_budget_cost is not None
                                else 0.0
                            ),
                            risk_score=0.05,
                            capacity_delta=-1,
                            period_key=pkey,
                            source_snapshot_ids=("snap-khh-mp",),
                            lease_admissibility=exit_eval,
                        ),
                    )
                )
            return {contract.store_id: tuple(opts)}

        constraints = NetPlanConstraints(
            max_budget=200_000.0,
            enforce_lease_admissibility=True,
            enforce_multiperiod_sequencing=True,
        )
        # 1. Lease expires end of 2026Q4: KEEP is admissible in 2026Q4, blocked in 2027Q1
        #    (forcing EXIT in 2027Q1 rather than KEEP@2027Q1).
        expiring_opts = _period_store_options(expiring_q4)
        keep_q1 = next(
            o for o in expiring_opts[expiring_q4.store_id]
            if o.period_key == "2027Q1" and o.action is NetworkAction.KEEP
        )
        assert keep_q1.lease_admissibility is not None
        assert not keep_q1.lease_admissibility.is_admissible
        assert keep_q1.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
        mip_ok, cpsat_ok, meta_ok = _solve_both(
            expiring_opts,
            constraints,
            alternative_limit=1,
            planning_horizon="2026-10-01..2027-03-31",
        )
        _assert_dual_solver_parity(mip_ok, cpsat_ok)
        assert cpsat_ok.solver_status == STATUS_OPTIMAL
        assert [(a.period_key, a.action) for a in cpsat_ok.selected_actions] == [
            ("2026Q4", NetworkAction.KEEP),
            ("2027Q1", NetworkAction.EXIT),
        ]
        assert meta_ok["lease_admissibility"]["simulated_data_only"] is True
        assert meta_ok["lease_admissibility"]["data_provenance"] == "SIMULATED_ONLY"

        # 2. If EXIT in 2026Q4 is blocked (break_clause_allowed=False) and in 2027Q1
        #    KEEP is blocked (expiry 2027-01-15) and EXIT is blocked (unmeasured penalty)
        #    -> INFEASIBLE with DIAG_LEASE_INADMISSIBLE.
        blocked_both = replace(
            base_store,
            lease_expiry_date=date(2027, 1, 15),
            renewal_option_flag=False,
            break_clause_allowed=False,
            early_termination_penalty=None,
        )
        mip_inf, cpsat_inf, _ = _solve_both(
            _period_store_options(blocked_both),
            constraints,
            alternative_limit=1,
            planning_horizon="2026-10-01..2027-03-31",
        )
        _assert_dual_solver_parity(mip_inf, cpsat_inf)
        assert cpsat_inf.solver_status == STATUS_INFEASIBLE
        assert any(
            d.violated_constraint == "DIAG_LEASE_INADMISSIBLE" for d in cpsat_inf.diagnostics
        )

    def test_simulated_lease_cannot_be_approved_as_authoritative_decision(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
        dataset = load_lease_dataset(PILOT_LEASE_DATASET_PATH)
        sim_store = dataset.stores_by_id["STR-KHH-002"]
        repo = InMemoryNetPlanRepository()
        tenant = "tenant-sim-guard"
        principal = "principal://network-director"
        role = "network-planning-authority"
        policy_repo = InMemoryDecisionPolicyRepository(
            [
                replace(
                    default_netplan_disclosure_policy(tenant),
                    effective_from=datetime(2020, 1, 1, tzinfo=UTC),
                )
            ]
        )
        constraints = NetPlanConstraints(
            max_budget=500_000.0,
            max_construction_days=100.0,
            max_equipment_units=10.0,
            max_labour_headcount=10.0,
            min_coverage_delta=-5.0,
            max_open_per_dilution_zone=1,
            enforce_lease_admissibility=True,
        )
        store_in = ExistingStoreInput(
            store_id="STR-KHH-002",
            baseline_gross_margin=100_000.0,
            source_snapshot_ids=("snap-store-khh",),
        )
        sim_opts = build_scenario_options(
            existing_stores=(store_in,),
            store_leases={"STR-KHH-002": sim_store},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        sim_opts = {
            k: tuple(
                replace(
                    o,
                    construction_days=0.0,
                    equipment_units=0.0,
                    labour_headcount=0.0,
                    coverage_delta=0.0,
                )
                for o in v
            )
            for k, v in sim_opts.items()
        }
        scenario_id = "scn-sim-guard-001"
        moment = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
        solved_sim = NetPlanProductionExecutor().execute(
            _scenario(sim_opts, constraints, scenario_id=scenario_id),
            alternative_limit=1,
        ).result
        baseline = ManagementBaselineInput(
            baseline_id=scenario_id,
            baseline_name="sim guard",
            scenario_id=scenario_id,
            actions_by_entity={a.entity_id: a.action for a in solved_sim.selected_actions},
            approval_receipt_id="rcpt-sim-guard-1",
            source_snapshot_ids=tuple(
                sorted({s for a in solved_sim.selected_actions for s in a.source_snapshot_ids})
            ),
            scope=f"tenant:{tenant}",
            release_id=HORIZON,
        )
        receipt = ManagementApprovalReceipt(
            receipt_id="rcpt-sim-guard-1",
            source_system="mgmt",
            principal_id=principal,
            principal_role=role,
            decision="APPROVED",
            approval_reference_id="APR-SIM-1",
            issued_at="2026-09-01T00:00:00Z",
            expires_at="2026-12-31T00:00:00Z",
            scenario_id=scenario_id,
            baseline_id=scenario_id,
            baseline_name="sim guard",
            scope=baseline.scope,
            release_id=HORIZON,
            policy_version=constraints.policy_version,
            actions_by_entity=baseline.actions_by_entity,
            source_snapshot_ids=baseline.source_snapshot_ids,
            baseline_content_hash=baseline.compute_canonical_hash(constraints=constraints),
            solver_problem_hash=compute_solver_problem_hash(sim_opts, constraints, 100_000.0, 1),
            receipt_hash="",
        )
        receipt = replace(receipt, receipt_hash=receipt.compute_receipt_hash())
        verifier = FixedManagementApprovalReceiptVerifier(
            receipts={receipt.receipt_id: receipt},
            source_system="mgmt",
            principal_id=principal,
            principal_role=role,
            clock=lambda: moment,
        )
        service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            approval_verifier=verifier,
            policy_repository=policy_repo,
        )
        scn = NetPlanScenario(
            scenario_id=scenario_id,
            tenant_id=tenant,
            scenario_name="sim guard",
            planning_horizon=HORIZON,
            options_by_entity=sim_opts,
            constraints=constraints,
            status=NetPlanScenarioStatus.DRAFT,
            created_at=moment,
            correlation_id="corr-sim-guard",
            evaluation_date=EVAL_DATE,
        )
        repo.save_scenario(scn)
        service.solve(scenario_id, solved_at=moment, alternative_limit=1)
        service.acknowledge_unmodelled_constraints(
            scenario_id,
            actor_id=principal,
            reason="sequencing accepted",
            acknowledged_classes=("SEQUENCING",),
            approval_receipt_id=receipt.receipt_id,
            acknowledged_at=moment,
        )
        service.submit_for_approval(scenario_id, actor="planner", occurred_at=moment)
        with pytest.raises(NetPlanApprovalError, match="simulated"):
            service.decide(
                scenario_id,
                actor_id=principal,
                reason="attempt to approve simulated lease solve",
                approval_receipt_id=receipt.receipt_id,
                decided_at=moment,
            )

        # Counterfactual: authoritative (is_simulated=False) lease record allows approval.
        auth_store = replace(
            sim_store,
            source_system="ERP_SAP",
            source_snapshot_id="SAP-AUTH-001",
            is_simulated=False,
        )
        auth_opts = build_scenario_options(
            existing_stores=(store_in,),
            store_leases={"STR-KHH-002": auth_store},
            planning_horizon=HORIZON,
            evaluation_date=EVAL_DATE,
            enforce_lease_admissibility=True,
        )
        auth_opts = {
            k: tuple(
                replace(
                    o,
                    construction_days=0.0,
                    equipment_units=0.0,
                    labour_headcount=0.0,
                    coverage_delta=0.0,
                )
                for o in v
            )
            for k, v in auth_opts.items()
        }
        auth_id = "scn-auth-guard-001"
        solved_auth = NetPlanProductionExecutor().execute(
            _scenario(auth_opts, constraints, scenario_id=auth_id),
            alternative_limit=1,
        ).result
        auth_baseline = ManagementBaselineInput(
            baseline_id=auth_id,
            baseline_name="auth guard",
            scenario_id=auth_id,
            actions_by_entity={a.entity_id: a.action for a in solved_auth.selected_actions},
            approval_receipt_id="rcpt-auth-guard-1",
            source_snapshot_ids=tuple(
                sorted({s for a in solved_auth.selected_actions for s in a.source_snapshot_ids})
            ),
            scope=f"tenant:{tenant}",
            release_id=HORIZON,
        )
        auth_receipt = ManagementApprovalReceipt(
            receipt_id="rcpt-auth-guard-1",
            source_system="mgmt",
            principal_id=principal,
            principal_role=role,
            decision="APPROVED",
            approval_reference_id="APR-AUTH-1",
            issued_at="2026-09-01T00:00:00Z",
            expires_at="2026-12-31T00:00:00Z",
            scenario_id=auth_id,
            baseline_id=auth_id,
            baseline_name="auth guard",
            scope=auth_baseline.scope,
            release_id=HORIZON,
            policy_version=constraints.policy_version,
            actions_by_entity=auth_baseline.actions_by_entity,
            source_snapshot_ids=auth_baseline.source_snapshot_ids,
            baseline_content_hash=auth_baseline.compute_canonical_hash(constraints=constraints),
            solver_problem_hash=compute_solver_problem_hash(auth_opts, constraints, 100_000.0, 1),
            receipt_hash="",
        )
        auth_receipt = replace(auth_receipt, receipt_hash=auth_receipt.compute_receipt_hash())
        auth_service = NetPlanService(
            repository=repo,
            production_executor=NetPlanProductionExecutor(),
            approval_verifier=FixedManagementApprovalReceiptVerifier(
                receipts={auth_receipt.receipt_id: auth_receipt},
                source_system="mgmt",
                principal_id=principal,
                principal_role=role,
                clock=lambda: moment,
            ),
            policy_repository=policy_repo,
        )
        repo.save_scenario(
            NetPlanScenario(
                scenario_id=auth_id,
                tenant_id=tenant,
                scenario_name="auth guard",
                planning_horizon=HORIZON,
                options_by_entity=auth_opts,
                constraints=constraints,
                status=NetPlanScenarioStatus.DRAFT,
                created_at=moment,
                correlation_id="corr-auth-guard",
                evaluation_date=EVAL_DATE,
            )
        )
        auth_service.solve(auth_id, solved_at=moment, alternative_limit=1)
        auth_service.acknowledge_unmodelled_constraints(
            auth_id,
            actor_id=principal,
            reason="sequencing accepted",
            acknowledged_classes=("SEQUENCING",),
            approval_receipt_id=auth_receipt.receipt_id,
            acknowledged_at=moment,
        )
        auth_service.submit_for_approval(auth_id, actor="planner", occurred_at=moment)
        approval = auth_service.decide(
            auth_id,
            actor_id=principal,
            reason="authoritative lease data approved",
            approval_receipt_id=auth_receipt.receipt_id,
            decided_at=moment,
        )
        assert approval.authentic_approval_verified is True
