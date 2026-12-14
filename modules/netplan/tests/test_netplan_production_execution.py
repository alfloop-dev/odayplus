"""Production NetPlan OSS execution contract tests."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from ortools.sat.python import cp_model

import modules.netplan.application.planning as planning
import modules.netplan.application.production as production
from modules.netplan import (
    ActionOption,
    CandidateSiteInput,
    ConstraintClass,
    ExistingStoreInput,
    InMemoryNetPlanRepository,
    NetPlanProductionExecutionError,
    NetPlanScenario,
    NetPlanScenarioStatus,
    NetPlanService,
    NetworkAction,
    compute_solver_problem_hash,
)
from solver.netplan import NetPlanConstraints, validate_network_plan_solve_result


def _service() -> tuple[NetPlanService, InMemoryNetPlanRepository, str]:
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = service.create_scenario(
        tenant_id="tenant-live",
        scenario_name="live network plan",
        planning_horizon="2026Q4",
        constraints=NetPlanConstraints(max_budget=500_000),
        existing_stores=(
            ExistingStoreInput(
                store_id="store-a",
                baseline_gross_margin=400_000,
                improve_gross_margin_uplift=80_000,
                improve_cost=90_000,
                source_snapshot_ids=("store-a-live",),
            ),
        ),
        candidate_sites=(
            CandidateSiteInput(
                candidate_site_id="site-b",
                expected_gross_margin=250_000,
                open_cost=180_000,
                risk_score=0.2,
                source_snapshot_ids=("site-b-live",),
            ),
        ),
        correlation_id="corr-netplan-live",
    )
    return service, repository, scenario.scenario_id


def test_production_netplan_executes_all_three_oss_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setattr(
        planning,
        "solve_network_plan",
        lambda **_kwargs: pytest.fail("legacy NetPlan fallback was called"),
    )
    calls = {"ortools": 0, "cvxpy": 0, "pymoo": 0}
    originals = (
        production.solve_robust_network_plan,
        production.solve_portfolio_frontier,
        cp_model.CpSolver.solve,
    )

    def ortools_spy(self, *args, **kwargs):
        calls["ortools"] += 1
        return originals[2](self, *args, **kwargs)

    def cvxpy_spy(**kwargs):
        calls["cvxpy"] += 1
        return originals[0](**kwargs)

    def pymoo_spy(**kwargs):
        calls["pymoo"] += 1
        kwargs.update(population_size=12, generations=4, seed=7)
        return originals[1](**kwargs)

    monkeypatch.setattr(cp_model.CpSolver, "solve", ortools_spy)
    monkeypatch.setattr(production, "solve_robust_network_plan", cvxpy_spy)
    monkeypatch.setattr(production, "solve_portfolio_frontier", pymoo_spy)
    service, _repository, scenario_id = _service()

    solve = service.solve(scenario_id)

    # The authoritative CP-SAT solve is followed by three no-good solves so
    # the production result exposes three real alternatives without falling
    # back to the library exhaustive solver.
    assert calls == {"ortools": 4, "cvxpy": 1, "pymoo": 1}
    engines = solve.execution_metadata["engines"]
    assert engines["authoritative"]["library"] == "ortools"
    assert engines["robust"]["library"] == "cvxpy"
    assert engines["frontier"]["library"] == "pymoo"
    assert engines["robust"]["selected_action_ids"]
    assert engines["frontier"]["candidates"]
    assert engines["authoritative"]["contract_version"] == solve.result.solver_version
    assert solve.execution_metadata["model_version"]
    assert solve.execution_metadata["feature_version"]
    assert solve.execution_metadata["policy_version"]
    assert solve.execution_metadata["source_snapshot_ids"] == [
        "site-b-live",
        "store-a-live",
    ]


def test_production_netplan_runtime_failure_leaves_scenario_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setattr(
        production,
        "_solve_ortools_cp_sat",
        lambda _scenario: (_ for _ in ()).throw(
            NetPlanProductionExecutionError("CP-SAT unavailable")
        ),
    )
    service, repository, scenario_id = _service()

    with pytest.raises(NetPlanProductionExecutionError):
        service.solve(scenario_id)

    assert repository.get_solve(scenario_id) is None
    assert repository.get_scenario(scenario_id).status is NetPlanScenarioStatus.DRAFT


def test_production_netplan_multiperiod_executes_all_engines_and_is_replayable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    options = {
        "store-a": (
            ActionOption(
                entity_id="store-a",
                action=NetworkAction.KEEP,
                expected_gross_margin=300_000.0,
                budget_cost=0.0,
                risk_score=0.1,
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
                period_key="2026Q4",
                source_snapshot_ids=("store-a-q4",),
            ),
            ActionOption(
                entity_id="store-a",
                action=NetworkAction.IMPROVE,
                expected_gross_margin=390_000.0,
                budget_cost=90_000.0,
                risk_score=0.2,
                construction_days=15.0,
                equipment_units=2.0,
                labour_headcount=2.0,
                coverage_delta=0.1,
                period_key="2026Q4",
                source_snapshot_ids=("store-a-q4",),
            ),
            ActionOption(
                entity_id="store-a",
                action=NetworkAction.KEEP,
                expected_gross_margin=310_000.0,
                budget_cost=0.0,
                risk_score=0.1,
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
                period_key="2027Q1",
                source_snapshot_ids=("store-a-q1",),
            ),
        ),
        "site-b": (
            ActionOption(
                entity_id="site-b",
                action=NetworkAction.OPEN,
                expected_gross_margin=240_000.0,
                budget_cost=140_000.0,
                risk_score=0.2,
                capacity_delta=1,
                construction_days=25.0,
                equipment_units=4.0,
                labour_headcount=4.0,
                coverage_delta=0.5,
                dilution_zone_id="hz-1",
                period_key="2026Q4",
                source_snapshot_ids=("site-b-q4",),
            ),
            ActionOption(
                entity_id="site-b",
                action=NetworkAction.KEEP,
                expected_gross_margin=0.0,
                budget_cost=0.0,
                risk_score=0.0,
                capacity_delta=0,
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
                period_key="2026Q4",
                source_snapshot_ids=("site-b-q4",),
                notes=("defer_candidate_site",),
            ),
            ActionOption(
                entity_id="site-b",
                action=NetworkAction.KEEP,
                expected_gross_margin=0.0,
                budget_cost=0.0,
                risk_score=0.0,
                capacity_delta=0,
                construction_days=0.0,
                equipment_units=0.0,
                labour_headcount=0.0,
                coverage_delta=0.0,
                period_key="2027Q1",
                source_snapshot_ids=("site-b-q1",),
                notes=("defer_candidate_site",),
            ),
        ),
    }
    constraints = NetPlanConstraints(
        max_budget=250_000.0,
        max_construction_days=50.0,
        max_equipment_units=8.0,
        max_labour_headcount=8.0,
        min_coverage_delta=0.0,
        max_open_per_dilution_zone=1,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 250_000.0, "2027Q1": 50_000.0},
    )
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = NetPlanScenario(
        scenario_id="scn-mp-prod-001",
        tenant_id="tenant-live",
        scenario_name="multiperiod live network plan",
        planning_horizon="2026-10-01..2027-03-31",
        options_by_entity=options,
        constraints=constraints,
        status=NetPlanScenarioStatus.DRAFT,
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        correlation_id="corr-mp-live",
    )
    repository.save_scenario(scenario)

    solve_1 = service.solve(scenario.scenario_id, alternative_limit=2)
    repository.save_scenario(scenario)
    solve_2 = service.solve(scenario.scenario_id, alternative_limit=2)

    expected_hash = compute_solver_problem_hash(
        options, constraints, 100_000.0, 2, scenario.model_version
    )
    assert solve_1.problem_hash == expected_hash
    assert solve_1.execution_metadata["problem_hash"] == expected_hash
    assert solve_1.execution_metadata["periods"] == ["2026Q4", "2027Q1"]
    engines = solve_1.execution_metadata["engines"]
    assert engines["authoritative"]["library"] == "ortools"
    assert engines["authoritative"]["contract_version"] == solve_1.result.solver_version
    assert engines["robust"]["library"] == "cvxpy"
    assert engines["frontier"]["library"] == "pymoo"
    assert ConstraintClass.SEQUENCING in solve_1.result.modelled_constraint_classes
    assert solve_1.result.to_dict() == solve_2.result.to_dict()
    assert validate_network_plan_solve_result(
        options_by_entity=options,
        constraints=constraints,
        solve_result=solve_1.result,
        alternative_limit=None,
        expected_solver_version=solve_1.result.solver_version,
    ) == ()

    # Input digest changes when period_key or per-period cap changes.
    shifted_constraints = NetPlanConstraints(
        max_budget=250_000.0,
        max_construction_days=50.0,
        max_equipment_units=8.0,
        max_labour_headcount=8.0,
        min_coverage_delta=0.0,
        max_open_per_dilution_zone=1,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 240_000.0, "2027Q1": 50_000.0},
    )
    assert (
        compute_solver_problem_hash(
            options, shifted_constraints, 100_000.0, 2, scenario.model_version
        )
        != expected_hash
    )


@pytest.mark.parametrize("engine", ["production", "library"])
def test_candidate_in_last_period_must_open_before_improving(engine: str) -> None:
    options = {
        "A": (
            ActionOption("A", NetworkAction.KEEP, 100, 0, 0, period_key="2026Q4"),
            ActionOption("A", NetworkAction.KEEP, 100, 0, 0, period_key="2027Q1"),
        ),
        "B": (
            ActionOption("B", NetworkAction.OPEN, 10, 0, 0, period_key="2027Q1"),
            ActionOption("B", NetworkAction.IMPROVE, 100, 0, 0, period_key="2027Q1"),
        ),
    }
    constraints = NetPlanConstraints(max_budget=100, enforce_multiperiod_sequencing=True)
    if engine == "production":
        scenario = NetPlanScenario(
            scenario_id="late-candidate",
            tenant_id="tenant-a",
            scenario_name="late candidate",
            planning_horizon="2026-10-01..2027-03-31",
            options_by_entity=options,
            constraints=constraints,
            status=NetPlanScenarioStatus.DRAFT,
            created_at=datetime(2026, 10, 1, tzinfo=UTC),
            correlation_id="late-candidate",
        )
        result = production._solve_ortools_cp_sat(scenario)
    else:
        result = planning.solve_network_plan(
            options_by_entity=options, constraints=constraints, isolate_process=False
        )

    assert [a.action for a in result.selected_actions if a.entity_id == "B"] == [
        NetworkAction.OPEN
    ]
    assert result.objective_value == 210
    assert validate_network_plan_solve_result(
        options_by_entity=options,
        constraints=constraints,
        solve_result=result,
        alternative_limit=None,
        expected_solver_version=result.solver_version,
    ) == ()
