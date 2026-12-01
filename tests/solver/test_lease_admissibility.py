"""Dual-solver lease admissibility hard-constraint tests (ODP-FR-NET-002 / D18).

Covers:
1. Lease contract validation and strict None (UNMEASURED) vs 0.0 (measured zero) semantics.
2. Admissibility evaluation across all 5 actions: OPEN, KEEP, IMPROVE, MOVE, EXIT.
3. Counterfactual matrix TC-LEASE-01 .. TC-LEASE-04 verified identically in both
   Library MIP (pywraplp/SCIP) and Production CP-SAT (OR-Tools) solvers.
4. Fail-closed guards when lease enforcement is enabled with missing evaluation.
5. End-to-end production code path using the simulated 5-store pilot dataset
   (docs/evidence/human-decisions/ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json)
   persisted in SQLite durable storage (000037_core_store_leases_sqlite.sql),
   explicitly verified as SIMULATED_ONLY provenance and swappable for real data
   with zero code changes.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from modules.netplan import (
    CandidateSiteInput,
    CandidateSiteLeaseTerms,
    ConstraintClass,
    ExistingStoreInput,
    LandlordConsentStatus,
    LeaseAdmissibilityChecker,
    LeaseAdmissibilityStatus,
    NetPlanConstraints,
    NetPlanProductionExecutionError,
    NetPlanProductionExecutor,
    NetPlanScenario,
    NetPlanScenarioStatus,
    NetPlanService,
    NetworkAction,
    StoreLeaseContract,
    build_scenario_options,
    load_lease_dataset,
    parse_planning_horizon,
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
    solve_network_plan,
)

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
) -> NetPlanScenario:
    return NetPlanScenario(
        scenario_id=scenario_id,
        tenant_id="tenant-pilot",
        scenario_name="lease-admissibility-test",
        planning_horizon=HORIZON,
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
):
    mip_result = solve_network_plan(
        options_by_entity=options,
        constraints=constraints,
        alternative_limit=alternative_limit,
        isolate_process=False,
    )
    cpsat_exec = NetPlanProductionExecutor().execute(
        _scenario(options, constraints),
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
    """Ensures Alembic migration 0030 and SQL DDL are properly wired."""

    def test_alembic_revision_0030_is_discovered_with_sql_companion(self) -> None:
        migrations_dir = REPO_ROOT / "infra" / "db" / "migrations" / "versions"
        steps = discover_migration_steps(migrations_dir)
        step_0030 = next((s for s in steps if s.revision == "0030"), None)
        assert step_0030 is not None
        asset_paths = [asset.path for asset in step_0030.assets]
        assert any(p.endswith("0030_core_store_leases.py") for p in asset_paths)
        assert any(p.endswith("000037_core_store_leases.sql") for p in asset_paths)
