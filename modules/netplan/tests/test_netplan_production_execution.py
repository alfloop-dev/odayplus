"""Production NetPlan OSS execution contract tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from ortools.sat.python import cp_model

import modules.netplan.application.planning as planning
import modules.netplan.application.production as production
import solver.netplan.optimizer as optimizer
from modules.netplan import (
    ActionOption,
    CandidateSiteInput,
    ConstraintClass,
    ExistingStoreInput,
    InMemoryNetPlanRepository,
    InvalidNetPlanTransitionError,
    LandlordConsentStatus,
    LeaseAdmissibilityStatus,
    ManagementApprovalReceipt,
    ManagementBaselineInput,
    NetPlanApprovalError,
    NetPlanProductionExecutionError,
    NetPlanScenario,
    NetPlanScenarioStatus,
    NetPlanService,
    NetworkAction,
    compute_solver_problem_hash,
    load_lease_dataset,
)
from modules.netplan.domain.planning import (
    OptionDomainContractError,
    ScenarioSolveRecord,
    apply_lease_admissibility_to_options,
)
from shared.governance import (
    InMemoryDecisionPolicyRepository,
    default_netplan_disclosure_policy,
)
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.repositories import DurableNetPlanRepository
from solver.netplan import (
    BUSINESS_UAT_VERIFIED,
    STATUS_OPTIMAL,
    CandidateSiteLeaseTerms,
    FixedManagementApprovalReceiptVerifier,
    LeaseAdmissibilityChecker,
    LeaseAdmissibilityResult,
    NetPlanConstraints,
    StoreLeaseContract,
    compare_solver_against_management_baseline,
    validate_network_plan_solve_result,
)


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
        options = {
            entity: tuple(replace(o, source_snapshot_ids=("late-candidate-simulated",)) for o in opts)
            for entity, opts in options.items()
        }
        scenario = replace(scenario, options_by_entity=options)
        result = production.NetPlanProductionExecutor().execute(
            scenario, alternative_limit=2
        ).result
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


def _multiperiod_scenario(options, constraints):
    return NetPlanScenario(
        scenario_id="multiperiod-review",
        tenant_id="tenant-simulated",
        scenario_name="SIMULATED regression",
        planning_horizon="2026-10-01..2027-03-31",
        options_by_entity=options,
        constraints=constraints,
        status=NetPlanScenarioStatus.DRAFT,
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        correlation_id="multiperiod-review",
    )


@pytest.mark.parametrize("alias", ["2026-Q4", "2026-10-01..2026-12-31"])
def test_period_alias_cannot_double_count_same_interval(alias: str) -> None:
    options = {"A": tuple(
        ActionOption("A", NetworkAction.KEEP, 100, 60, 0, period_key=p,
                     source_snapshot_ids=("simulated-period-alias",))
        for p in ("2026Q4", alias)
    )}
    constraints = NetPlanConstraints(
        max_budget=120, enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 60},
    )
    with pytest.raises(production.NetPlanProductionInputError, match="period.*alias"):
        production.NetPlanProductionExecutor().execute(
            _multiperiod_scenario(options, constraints), alternative_limit=1
        )
    with pytest.raises(ValueError, match="period.*alias"):
        compute_solver_problem_hash(options, constraints, 100_000)
    with pytest.raises(ValueError, match="period.*alias"):
        planning.solve_network_plan(
            options_by_entity=options, constraints=constraints, isolate_process=False
        )


@pytest.mark.parametrize("attribute", ["construction_days", "equipment_units", "labour_headcount"])
@pytest.mark.parametrize("global_cap", [False, True])
def test_sub_cent_resource_overflow_is_not_a_feasible_plan(attribute, global_cap) -> None:
    options = {"A": tuple(
        ActionOption("A", NetworkAction.KEEP, 100, 0, 0, period_key=p,
                     source_snapshot_ids=("simulated-resource-precision",),
                     **{attribute: value})
        for p, value in (("2026Q4", 1.004), ("2027Q1", 0))
    )}
    cap_name = f"max_{attribute}" + ("" if global_cap else "_by_period")
    constraints = NetPlanConstraints(
        max_budget=100, enforce_multiperiod_sequencing=True,
        **{cap_name: 1 if global_cap else {"2026Q4": 1}},
    )
    result = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, constraints), alternative_limit=2
    ).result
    assert result.infeasible
    assert any(d.violated_constraint.startswith(cap_name) for d in result.diagnostics)
    assert validate_network_plan_solve_result(
        options_by_entity=options, constraints=constraints, solve_result=result,
        alternative_limit=None, expected_solver_version=result.solver_version,
    ) == ()


def test_update_scenario_evaluates_each_lease_period_and_replays(monkeypatch) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3] / "docs/evidence/human-decisions/"
        "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    contract = replace(
        dataset.stores_by_id["STR-KHH-002"], lease_expiry_date=date(2026, 12, 31),
        renewal_option_flag=False, early_termination_penalty=0,
        restoration_cost_estimate=0,
    )
    options = {contract.store_id: tuple(
        ActionOption(contract.store_id, action, gm, 0, 0, period_key=period,
                     source_snapshot_ids=("simulated-period-lease",))
        for period in ("2026Q4", "2027Q1")
        for action, gm in ((NetworkAction.KEEP, 100), (NetworkAction.EXIT, 0))
    )}
    constraints = NetPlanConstraints(
        max_budget=100, enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    repository = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repository)
    scenario = _multiperiod_scenario(options, constraints)
    repository.save_scenario(scenario)
    updated = service.update_scenario(
        scenario.scenario_id, store_leases={contract.store_id: contract}
    )
    first_keep = updated.options_by_entity[contract.store_id][0]
    assert first_keep.lease_admissibility.is_admissible
    assert "2026-12-31" in first_keep.lease_admissibility.reason
    first = service.solve(scenario.scenario_id, alternative_limit=2)
    again = service.update_scenario(
        scenario.scenario_id, store_leases={contract.store_id: contract}
    )
    assert again.options_by_entity == updated.options_by_entity
    second = service.solve(scenario.scenario_id, alternative_limit=2)
    assert [(a.period_key, a.action) for a in first.result.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP), ("2027Q1", NetworkAction.EXIT),
    ]
    assert first.problem_hash == second.problem_hash
    assert first.result.to_dict() == second.result.to_dict()
    assert first.execution_metadata["lease_admissibility"]["simulated_data_only"]
    with pytest.raises(ValueError, match="evaluation_date is after period_key"):
        service.update_scenario(
            scenario.scenario_id, evaluation_date=date(2027, 1, 1),
            store_leases={contract.store_id: contract},
        )
    with pytest.raises(ValueError, match="outside planning_horizon"):
        service.update_scenario(
            scenario.scenario_id, planning_horizon="2026Q4",
            store_leases={contract.store_id: contract},
        )
    assert validate_network_plan_solve_result(
        options_by_entity=updated.options_by_entity, constraints=constraints,
        solve_result=first.result, alternative_limit=None,
        expected_solver_version=first.result.solver_version,
    ) == ()


def test_precision_applies_to_alternatives_and_exact_boundary() -> None:
    options = {"A": (
        ActionOption("A", NetworkAction.KEEP, 100, 0, 0, construction_days=0.004,
                     period_key="2026Q4", source_snapshot_ids=("simulated-precision",)),
        ActionOption("A", NetworkAction.IMPROVE, 200, 0, 0, construction_days=1.004,
                     period_key="2026Q4", source_snapshot_ids=("simulated-precision",)),
        ActionOption("A", NetworkAction.EXIT, 0, 0, 0, construction_days=0,
                     period_key="2026Q4", source_snapshot_ids=("simulated-precision",)),
        ActionOption("A", NetworkAction.KEEP, 100, 0, 0, construction_days=0.996,
                     period_key="2027Q1", source_snapshot_ids=("simulated-precision",)),
    )}
    constraints = NetPlanConstraints(
        max_budget=100, enforce_multiperiod_sequencing=True,
        max_construction_days=1, max_construction_days_by_period={"2026Q4": 1},
    )
    result = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, constraints), alternative_limit=3
    ).result
    assert [a.action for a in result.selected_actions] == [NetworkAction.KEEP, NetworkAction.KEEP]
    assert result.alternatives
    assert all(
        a.action is not NetworkAction.IMPROVE
        for candidate in result.alternatives for a in candidate.actions
    )
    assert validate_network_plan_solve_result(
        options_by_entity=options, constraints=constraints, solve_result=result,
        alternative_limit=None, expected_solver_version=result.solver_version,
    ) == ()


def test_candidate_post_open_actions_require_store_lease_and_keep_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    site_id = "CND-TXG-CENTRAL-02"
    site_terms = dataset.candidates_by_id[site_id]
    base_constraints = NetPlanConstraints(
        max_budget=10.0,
        max_budget_by_period={"2027Q1": 0.0},
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )

    # 1. Candidate Q4 OPEN (cost 10) + Q1 IMPROVE (cost 100) without store_leases:
    #    Q1 IMPROVE must NOT be treated as a zero-cost defer; missing store lease
    #    must reject fail-closed as UNMEASURED and make the scenario INFEASIBLE.
    improve_options = {
        site_id: (
            ActionOption(
                site_id,
                NetworkAction.OPEN,
                100.0,
                10.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                site_id,
                NetworkAction.IMPROVE,
                100.0,
                100.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    repo_1 = InMemoryNetPlanRepository()
    svc_1 = NetPlanService(repository=repo_1)
    repo_1.save_scenario(_multiperiod_scenario(improve_options, base_constraints))
    updated_1 = svc_1.update_scenario(
        "multiperiod-review", candidate_leases={site_id: site_terms}
    )
    q1_improve = updated_1.options_by_entity[site_id][1]
    assert q1_improve.budget_cost == 100.0
    assert q1_improve.lease_admissibility is not None
    assert q1_improve.lease_admissibility.status is LeaseAdmissibilityStatus.UNMEASURED
    assert (
        q1_improve.lease_admissibility.evidence_snapshot_id
        == "missing-store-lease-contract"
    )
    solve_1 = svc_1.solve("multiperiod-review", alternative_limit=2)
    assert solve_1.result.infeasible
    assert any(
        d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
        for d in solve_1.result.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_1.options_by_entity,
            constraints=base_constraints,
            solve_result=solve_1.result,
            alternative_limit=None,
            expected_solver_version=solve_1.result.solver_version,
        )
        == ()
    )

    # 2. Same scenario WITH a measured SIMULATED store lease for the opened site:
    #    Q1 IMPROVE keeps adjusted_budget_cost=100.0, preserves SIMULATED provenance,
    #    and is blocked by max_budget / max_budget_by_period.2027Q1.
    post_open_store_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        store_id=site_id,
        lease_expiry_date=date(2028, 12, 31),
        alteration_permitted=True,
        landlord_consent_status=LandlordConsentStatus.APPROVED,
    )
    updated_2 = svc_1.update_scenario(
        "multiperiod-review",
        store_leases={site_id: post_open_store_lease},
        candidate_leases={site_id: site_terms},
    )
    q1_improve_measured = updated_2.options_by_entity[site_id][1]
    assert q1_improve_measured.budget_cost == 100.0
    assert q1_improve_measured.lease_admissibility is not None
    assert q1_improve_measured.lease_admissibility.is_admissible
    assert q1_improve_measured.lease_admissibility.adjusted_budget_cost == 100.0
    assert q1_improve_measured.lease_admissibility.is_simulated is True
    assert (
        q1_improve_measured.lease_admissibility.evidence_snapshot_id
        == post_open_store_lease.source_snapshot_id
    )
    solve_2 = svc_1.solve("multiperiod-review", alternative_limit=2)
    assert solve_2.result.infeasible
    assert {d.violated_constraint for d in solve_2.result.diagnostics} >= {
        "max_budget",
        "max_budget_by_period.2027Q1",
    }
    assert solve_2.execution_metadata["lease_admissibility"]["simulated_data_only"] is True
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_2.options_by_entity,
            constraints=base_constraints,
            solve_result=solve_2.result,
            alternative_limit=None,
            expected_solver_version=solve_2.result.solver_version,
        )
        == ()
    )

    # 3. Candidate Q4 OPEN (cost 10) + Q1 MOVE to no-terms (cost 100):
    #    MOVE must go through dual-side evaluate_move and preserve missing evidence.
    move_options = {
        site_id: (
            ActionOption(
                site_id,
                NetworkAction.OPEN,
                100.0,
                10.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                site_id,
                NetworkAction.MOVE,
                100.0,
                100.0,
                0.0,
                period_key="2027Q1",
                destination_site_id="no-terms",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    repo_3 = InMemoryNetPlanRepository()
    svc_3 = NetPlanService(repository=repo_3)
    repo_3.save_scenario(_multiperiod_scenario(move_options, base_constraints))
    updated_3 = svc_3.update_scenario(
        "multiperiod-review", candidate_leases={site_id: site_terms}
    )
    q1_move = updated_3.options_by_entity[site_id][1]
    assert q1_move.budget_cost == 100.0
    assert q1_move.lease_admissibility is not None
    assert q1_move.lease_admissibility.status is LeaseAdmissibilityStatus.UNMEASURED
    assert (
        q1_move.lease_admissibility.evidence_snapshot_id
        == "missing-source+missing-dest"
    )
    solve_3 = svc_3.solve("multiperiod-review", alternative_limit=2)
    assert solve_3.result.infeasible
    assert any(
        d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
        for d in solve_3.result.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_3.options_by_entity,
            constraints=base_constraints,
            solve_result=solve_3.result,
            alternative_limit=None,
            expected_solver_version=solve_3.result.solver_version,
        )
        == ()
    )

    # 4. Actual deferral (KEEP with defer_candidate_site and budget_cost=0.0)
    #    remains zero-cost with candidate site lease provenance.
    defer_options = {
        site_id: (
            ActionOption(
                site_id,
                NetworkAction.OPEN,
                100.0,
                10.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                site_id,
                NetworkAction.KEEP,
                0.0,
                0.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
                notes=("defer_candidate_site",),
            ),
            ActionOption(
                site_id,
                NetworkAction.KEEP,
                0.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
                notes=("defer_candidate_site",),
            ),
        )
    }
    repo_4 = InMemoryNetPlanRepository()
    svc_4 = NetPlanService(repository=repo_4)
    repo_4.save_scenario(_multiperiod_scenario(defer_options, base_constraints))
    updated_4 = svc_4.update_scenario(
        "multiperiod-review", candidate_leases={site_id: site_terms}
    )
    defer_q4 = updated_4.options_by_entity[site_id][1]
    assert defer_q4.budget_cost == 0.0
    assert defer_q4.lease_admissibility is not None
    assert defer_q4.lease_admissibility.is_admissible
    assert defer_q4.lease_admissibility.evidence_snapshot_id == site_terms.source_snapshot_id
    assert defer_q4.lease_admissibility.is_simulated is True


@pytest.mark.parametrize("global_cap", [False, True])
def test_sub_cent_and_float_boundary_budget_precision_in_cpsat_and_validation(
    global_cap: bool,
) -> None:
    # 1.004 > 1 must be infeasible in CP-SAT, diagnostics, and validation.
    over_options = {
        "A": (
            ActionOption(
                "A",
                NetworkAction.KEEP,
                100.0,
                1.004,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("sim-budget-precision",),
            ),
            ActionOption(
                "A",
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("sim-budget-precision",),
            ),
        )
    }
    over_constraints = NetPlanConstraints(
        max_budget=1.0 if global_cap else 10.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={} if global_cap else {"2026Q4": 1.0},
    )
    over_result = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(over_options, over_constraints), alternative_limit=2
    ).result
    assert over_result.infeasible
    expected_diag = "max_budget" if global_cap else "max_budget_by_period.2026Q4"
    assert any(d.violated_constraint == expected_diag for d in over_result.diagnostics)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=over_options,
            constraints=over_constraints,
            solve_result=over_result,
            alternative_limit=None,
            expected_solver_version=over_result.solver_version,
        )
        == ()
    )

    # 0.10 + 0.20 == 0.30 (exact Decimal boundary, avoiding 0.30000000000000004),
    # while an alternative IMPROVE at 0.204 (sum 0.304 > 0.30) must be rejected.
    exact_options = {
        "A": (
            ActionOption(
                "A",
                NetworkAction.KEEP,
                100.0,
                0.10,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("sim-budget-exact",),
            ),
            ActionOption(
                "A",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("sim-budget-exact",),
            ),
            ActionOption(
                "A",
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("sim-budget-exact",),
            ),
        ),
        "B": (
            ActionOption(
                "B",
                NetworkAction.KEEP,
                100.0,
                0.20,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("sim-budget-exact",),
            ),
            ActionOption(
                "B",
                NetworkAction.IMPROVE,
                250.0,
                0.304,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("sim-budget-exact",),
            ),
            ActionOption(
                "B",
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("sim-budget-exact",),
            ),
        ),
    }
    exact_constraints = NetPlanConstraints(
        max_budget=0.30 if global_cap else 10.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={} if global_cap else {"2026Q4": 0.30},
    )
    exact_result = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(exact_options, exact_constraints), alternative_limit=3
    ).result
    assert exact_result.solver_status == "optimal"
    assert exact_result.budget_usage == 0.3
    assert exact_result.alternatives
    assert all(
        a.action is not NetworkAction.IMPROVE
        for cand in exact_result.alternatives
        for a in cand.actions
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=exact_options,
            constraints=exact_constraints,
            solve_result=exact_result,
            alternative_limit=None,
            expected_solver_version=exact_result.solver_version,
        )
        == ()
    )


@pytest.mark.parametrize(
    "field_name",
    [
        "max_budget_by_period",
        "max_construction_days_by_period",
        "max_equipment_units_by_period",
        "max_labour_headcount_by_period",
    ],
)
def test_period_cap_mapping_rejects_conflicting_normalized_keys(field_name: str) -> None:
    with pytest.raises(ValueError, match="conflicting period_key"):
        NetPlanConstraints(max_budget=100.0, **{field_name: {" 2026Q4": 1.0, "2026Q4": 100.0}})


def test_single_period_nine_stores_four_options_solves_verifies_and_approves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    options = {
        f"STR-{i:02d}": (
            ActionOption(
                f"STR-{i:02d}",
                NetworkAction.KEEP,
                100_000.0,
                10_000.0,
                0.1,
                construction_days=2.0,
                equipment_units=1.0,
                labour_headcount=1.0,
                coverage_delta=0.0,
                source_snapshot_ids=("sim-9x4",),
            ),
            ActionOption(
                f"STR-{i:02d}",
                NetworkAction.IMPROVE,
                150_000.0,
                25_000.0,
                0.1,
                construction_days=5.0,
                equipment_units=2.0,
                labour_headcount=2.0,
                coverage_delta=0.1,
                source_snapshot_ids=("sim-9x4",),
            ),
            ActionOption(
                f"STR-{i:02d}",
                NetworkAction.MOVE,
                130_000.0,
                30_000.0,
                0.2,
                construction_days=6.0,
                equipment_units=2.0,
                labour_headcount=2.0,
                coverage_delta=0.05,
                destination_site_id=f"DST-{i:02d}",
                source_snapshot_ids=("sim-9x4",),
            ),
            ActionOption(
                f"STR-{i:02d}",
                NetworkAction.EXIT,
                0.0,
                5_000.0,
                0.05,
                capacity_delta=-1,
                construction_days=1.0,
                equipment_units=0.0,
                labour_headcount=1.0,
                coverage_delta=-0.2,
                source_snapshot_ids=("sim-9x4",),
            ),
        )
        for i in range(9)
    }
    constraints = NetPlanConstraints(
        max_budget=150_000.0,
        max_construction_days=40.0,
        max_equipment_units=20.0,
        max_labour_headcount=20.0,
        min_coverage_delta=-1.0,
        max_open_per_dilution_zone=1,
    )
    scenario_id = "scn-9x4-approve"
    tenant = "tenant-9x4"
    principal = "principal://network-director"
    role = "network-planning-authority"
    moment = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
    scenario = NetPlanScenario(
        scenario_id=scenario_id,
        tenant_id=tenant,
        scenario_name="single-period 9x4",
        planning_horizon="2026Q4",
        options_by_entity=options,
        constraints=constraints,
        status=NetPlanScenarioStatus.DRAFT,
        created_at=moment,
        correlation_id="corr-9x4",
    )
    repo = InMemoryNetPlanRepository()
    repo.save_scenario(scenario)
    executed = production.NetPlanProductionExecutor().execute(scenario, alternative_limit=2).result
    assert executed.solver_status == "optimal"
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=constraints,
            solve_result=executed,
            alternative_limit=None,
            expected_solver_version=executed.solver_version,
        )
        == ()
    )

    # Suboptimal tampered result must still be rejected by independent SCIP proof.
    suboptimal_actions = tuple(options[f"STR-{i:02d}"][0] for i in range(9))
    suboptimal_candidate = optimizer._candidate_from_selected(
        list(suboptimal_actions), constraints, 100_000.0, options_by_entity=options,
    )
    tampered = replace(
        executed,
        selected_actions=suboptimal_candidate.actions,
        objective_value=suboptimal_candidate.objective_value,
        expected_gross_margin=suboptimal_candidate.expected_gross_margin,
        budget_usage=suboptimal_candidate.budget_usage,
        average_risk=suboptimal_candidate.average_risk,
        capacity_delta=suboptimal_candidate.capacity_delta,
        action_counts=suboptimal_candidate.action_counts,
        binding_constraints=suboptimal_candidate.binding_constraints,
        alternatives=(),
    )
    assert "optimality_claim_mismatch" in validate_network_plan_solve_result(
        options_by_entity=options,
        constraints=constraints,
        solve_result=tampered,
        alternative_limit=None,
        expected_solver_version=executed.solver_version,
    )

    # Full governed approval succeeds on 9x4.
    baseline = ManagementBaselineInput(
        baseline_id=scenario_id,
        baseline_name=scenario.scenario_name,
        scenario_id=scenario_id,
        actions_by_entity={a.entity_id: a.action for a in executed.selected_actions},
        approval_receipt_id="rcpt-9x4-1",
        source_snapshot_ids=("sim-9x4",),
        scope=f"tenant:{tenant}",
        release_id="2026Q4",
    )
    receipt = ManagementApprovalReceipt(
        receipt_id="rcpt-9x4-1",
        source_system="mgmt",
        principal_id=principal,
        principal_role=role,
        decision="APPROVED",
        approval_reference_id="APR-9X4-1",
        issued_at="2026-09-01T00:00:00Z",
        expires_at="2026-12-31T00:00:00Z",
        scenario_id=scenario_id,
        baseline_id=scenario_id,
        baseline_name=scenario.scenario_name,
        scope=baseline.scope,
        release_id="2026Q4",
        policy_version=constraints.policy_version,
        actions_by_entity=baseline.actions_by_entity,
        source_snapshot_ids=baseline.source_snapshot_ids,
        baseline_content_hash=baseline.compute_canonical_hash(constraints=constraints),
        solver_problem_hash=compute_solver_problem_hash(
            options, constraints, 100_000.0, 2, scenario.model_version
        ),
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
    policy_repo = InMemoryDecisionPolicyRepository(
        [
            replace(
                default_netplan_disclosure_policy(tenant),
                effective_from=datetime(2020, 1, 1, tzinfo=UTC),
            )
        ]
    )
    service = NetPlanService(
        repository=repo,
        production_executor=production.NetPlanProductionExecutor(),
        approval_verifier=verifier,
        policy_repository=policy_repo,
    )
    service.solve(scenario_id, solved_at=moment, alternative_limit=2)
    service.acknowledge_unmodelled_constraints(
        scenario_id,
        actor_id=principal,
        reason="lease and sequencing accepted",
        acknowledged_classes=("LEASE", "SEQUENCING"),
        approval_receipt_id=receipt.receipt_id,
        acknowledged_at=moment,
    )
    service.submit_for_approval(scenario_id, actor="planner", occurred_at=moment)
    approved = service.decide(
        scenario_id,
        actor_id=principal,
        reason="approve 9x4 plan",
        approval_receipt_id=receipt.receipt_id,
        decided_at=moment,
    )
    assert approved.is_approved
    assert repo.get_scenario(scenario_id).status is NetPlanScenarioStatus.APPROVED


def test_large_independent_search_is_bounded_and_cannot_enable_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2**20 combinations cannot be exhaustively enumerated; production CP-SAT
    # still executes, independent SCIP verification proves optimality when
    # available, and verification fails closed whenever exhaustive ranking is
    # requested or SCIP cannot independently prove the claim.
    options = {str(i): tuple(
        ActionOption(str(i), action, gm, 0, 0,
                     source_snapshot_ids=("simulated-search-bound",))
        for action, gm in ((NetworkAction.KEEP, 100), (NetworkAction.EXIT, 0))
    ) for i in range(20)}
    constraints = NetPlanConstraints(max_budget=100)
    scenario = _multiperiod_scenario(options, constraints)
    result = production.NetPlanProductionExecutor().execute(scenario, alternative_limit=0).result
    assert result.solver_status == "optimal"
    assert validate_network_plan_solve_result(
        options_by_entity=options, constraints=constraints, solve_result=result,
        alternative_limit=None, expected_solver_version=result.solver_version,
    ) == ()
    assert validate_network_plan_solve_result(
        options_by_entity=options, constraints=constraints, solve_result=result,
        alternative_limit=1, expected_solver_version=result.solver_version,
    ) == ("independent_verification_search_limit",)

    with monkeypatch.context() as ctx:
        class _MissingScip:
            @staticmethod
            def CreateSolver(_name: str):
                return None

        class _FakePywraplp:
            Solver = _MissingScip

        ctx.setattr(optimizer, "_pywraplp", lambda: _FakePywraplp)
        assert validate_network_plan_solve_result(
            options_by_entity=options, constraints=constraints, solve_result=result,
            alternative_limit=None, expected_solver_version=result.solver_version,
        ) == ("independent_verification_search_limit",)

    impossible_21 = replace(
        scenario, constraints=replace(constraints, min_action_counts={NetworkAction.KEEP: 21})
    )
    infeasible_21 = production.NetPlanProductionExecutor().execute(
        impossible_21, alternative_limit=0
    ).result
    assert infeasible_21.infeasible
    assert {d.violated_constraint for d in infeasible_21.diagnostics} >= {
        "min_action_counts.KEEP",
    }

    costly_options = {
        str(i): tuple(
            ActionOption(
                str(i),
                action,
                gm,
                1.0,
                0,
                source_snapshot_ids=("simulated-search-bound",),
            )
            for action, gm in ((NetworkAction.KEEP, 100), (NetworkAction.EXIT, 0))
        )
        for i in range(20)
    }
    infeasible_budget = _multiperiod_scenario(
        costly_options,
        replace(
            constraints,
            max_budget=1.0,
            min_action_counts={NetworkAction.KEEP: 1},
        ),
    )
    diagnosed = production.NetPlanProductionExecutor().execute(
        infeasible_budget, alternative_limit=0
    ).result
    assert diagnosed.infeasible
    assert {d.violated_constraint for d in diagnosed.diagnostics} >= {
        "diagnostic_search_limit",
        "max_budget",
    }


def _pilot_lease_dataset():
    return load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )


def test_post_move_exit_uses_destination_lease_and_never_recharges_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    source_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        restoration_cost_estimate=10.0,
    )
    dest_candidate = dataset.candidates_by_id["CND-TXG-CENTRAL-02"]
    constraints = NetPlanConstraints(
        max_budget=20.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )

    # 1. Negative: Q4 MOVE -> CND-TXG-CENTRAL-02, Q1 EXIT, NO post-move store lease.
    #    Must fail closed instead of reusing STR-KHH-002's lease and double-charging restoration.
    move_only_options = {
        "STR-KHH-002": (
            ActionOption(
                "STR-KHH-002",
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2026Q4",
                destination_site_id="CND-TXG-CENTRAL-02",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "STR-KHH-002",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.0,
                period_key="2027Q1",
                capacity_delta=-1,
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    repo_1 = InMemoryNetPlanRepository()
    svc_1 = NetPlanService(repository=repo_1)
    repo_1.save_scenario(_multiperiod_scenario(move_only_options, constraints))
    updated_1 = svc_1.update_scenario(
        "multiperiod-review",
        store_leases={"STR-KHH-002": source_lease},
        candidate_leases={"CND-TXG-CENTRAL-02": dest_candidate},
    )
    solve_1 = svc_1.solve("multiperiod-review", alternative_limit=2)
    assert solve_1.result.infeasible
    assert any(
        d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
        for d in solve_1.result.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_1.options_by_entity,
            constraints=constraints,
            solve_result=solve_1.result,
            alternative_limit=None,
            expected_solver_version=solve_1.result.solver_version,
        )
        == ()
    )

    # 2. Mixed branch: Q4 offers KEEP (gm=10) + MOVE -> CND-TXG-CENTRAL-02 (gm=500),
    #    Q1 offers EXIT, still NO post-move store lease.
    #    Must choose KEEP -> EXIT (restoration charged once = 10), never MOVE -> EXIT.
    mixed_options = {
        "STR-KHH-002": (
            ActionOption(
                "STR-KHH-002",
                NetworkAction.KEEP,
                10.0,
                0.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            *move_only_options["STR-KHH-002"],
        )
    }
    repo_2 = InMemoryNetPlanRepository()
    svc_2 = NetPlanService(repository=repo_2)
    repo_2.save_scenario(_multiperiod_scenario(mixed_options, constraints))
    updated_2 = svc_2.update_scenario(
        "multiperiod-review",
        store_leases={"STR-KHH-002": source_lease},
        candidate_leases={"CND-TXG-CENTRAL-02": dest_candidate},
    )
    solve_2 = svc_2.solve("multiperiod-review", alternative_limit=2)
    assert solve_2.result.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in solve_2.result.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.EXIT),
    ]
    assert solve_2.result.budget_usage == 10.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_2.options_by_entity,
            constraints=constraints,
            solve_result=solve_2.result,
            alternative_limit=None,
            expected_solver_version=solve_2.result.solver_version,
        )
        == ()
    )

    # 3. Positive counterfactual: explicit post-move store lease for CND-TXG-CENTRAL-02
    #    allows MOVE -> EXIT and charges source (10) + destination (5) = 15, not 20.
    post_move_lease = replace(
        source_lease,
        store_id="CND-TXG-CENTRAL-02",
        lease_contract_id="SIM-CNT-POST-MOVE-02",
        lease_expiry_date=date(2028, 12, 31),
        early_termination_penalty=0.0,
        restoration_cost_estimate=5.0,
        break_clause_allowed=True,
        break_notice_months=0,
    )
    repo_3 = InMemoryNetPlanRepository()
    svc_3 = NetPlanService(repository=repo_3)
    repo_3.save_scenario(_multiperiod_scenario(move_only_options, constraints))
    updated_3 = svc_3.update_scenario(
        "multiperiod-review",
        store_leases={
            "STR-KHH-002": source_lease,
            "CND-TXG-CENTRAL-02": post_move_lease,
        },
        candidate_leases={"CND-TXG-CENTRAL-02": dest_candidate},
    )
    solve_3 = svc_3.solve("multiperiod-review", alternative_limit=2)
    assert solve_3.result.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in solve_3.result.selected_actions] == [
        ("2026Q4", NetworkAction.MOVE),
        ("2027Q1", NetworkAction.EXIT),
    ]
    assert solve_3.result.budget_usage == 15.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_3.options_by_entity,
            constraints=constraints,
            solve_result=solve_3.result,
            alternative_limit=None,
            expected_solver_version=solve_3.result.solver_version,
        )
        == ()
    )


def test_open_with_destination_site_id_checks_destination_lease_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    entity_id = "CND-TXG-CENTRAL-02"
    expired_dest = "CND-KHH-EXPIRED-03"
    post_open_store_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        store_id=entity_id,
        lease_expiry_date=date(2028, 12, 31),
    )
    options = {
        entity_id: (
            ActionOption(
                entity_id,
                NetworkAction.OPEN,
                100.0,
                10.0,
                0.0,
                period_key="2026Q4",
                destination_site_id=expired_dest,
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                entity_id,
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    constraints = NetPlanConstraints(
        max_budget=20.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)
    repo.save_scenario(_multiperiod_scenario(options, constraints))
    updated = svc.update_scenario(
        "multiperiod-review",
        store_leases={entity_id: post_open_store_lease},
        candidate_leases={
            entity_id: dataset.candidates_by_id[entity_id],
            expired_dest: dataset.candidates_by_id[expired_dest],
        },
    )
    open_opt = updated.options_by_entity[entity_id][0]
    assert open_opt.lease_admissibility is not None
    assert open_opt.lease_admissibility.entity_id == expired_dest
    assert open_opt.lease_admissibility.status is LeaseAdmissibilityStatus.INFEASIBLE_WINDOW
    assert "signing_deadline" in open_opt.lease_admissibility.reason
    solved = svc.solve("multiperiod-review", alternative_limit=2)
    assert solved.result.infeasible
    assert any(
        d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
        for d in solved.result.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated.options_by_entity,
            constraints=constraints,
            solve_result=solved.result,
            alternative_limit=None,
            expected_solver_version=solved.result.solver_version,
        )
        == ()
    )

    # Guard: even if a caller injects a feasible LeaseAdmissibilityResult stamped for
    # CND-TXG-CENTRAL-02 onto an OPEN targeting CND-KHH-EXPIRED-03, both CP-SAT and
    # the independent checker reject the destination mismatch.
    txg_eval = updated.options_by_entity[entity_id][0].lease_admissibility
    assert txg_eval is not None
    forged_eval = replace(
        txg_eval,
        entity_id=entity_id,
        status=LeaseAdmissibilityStatus.FEASIBLE,
        fail_closed_triggered=False,
        adjusted_budget_cost=10.0,
    )
    tampered_open = replace(open_opt, lease_admissibility=forged_eval)
    assert not optimizer._option_is_lease_admissible(tampered_open, constraints)


def test_lease_admissibility_preserves_sub_cent_cost_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    store_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        lease_expiry_date=date(2028, 12, 31),
    )
    options = {
        "STR-KHH-002": (
            ActionOption(
                "STR-KHH-002",
                NetworkAction.KEEP,
                100.0,
                1.004,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "STR-KHH-002",
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    constraints = NetPlanConstraints(
        max_budget=10.0,
        max_budget_by_period={"2026Q4": 1.0},
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)
    repo.save_scenario(_multiperiod_scenario(options, constraints))
    updated = svc.update_scenario(
        "multiperiod-review",
        store_leases={"STR-KHH-002": store_lease},
    )
    q4_keep = updated.options_by_entity["STR-KHH-002"][0]
    assert q4_keep.budget_cost == 1.004
    assert q4_keep.lease_admissibility is not None
    assert q4_keep.lease_admissibility.adjusted_budget_cost == 1.004
    solved = svc.solve("multiperiod-review", alternative_limit=2)
    assert solved.result.infeasible
    assert any(
        d.violated_constraint == "max_budget_by_period.2026Q4"
        for d in solved.result.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated.options_by_entity,
            constraints=constraints,
            solve_result=solved.result,
            alternative_limit=None,
            expected_solver_version=solved.result.solver_version,
        )
        == ()
    )


def test_candidate_operating_keep_before_open_is_rejected_while_defer_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    site_id = "CND-TXG-CENTRAL-02"
    constraints = NetPlanConstraints(
        max_budget=10.0,
        enforce_multiperiod_sequencing=True,
    )

    # 1. Negative: Q4 normal KEEP (no defer_candidate_site, cost 1) before Q1 OPEN (cost 9)
    #    cannot operate before opening.
    operating_before_open = {
        site_id: (
            ActionOption(
                site_id,
                NetworkAction.KEEP,
                100.0,
                1.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                site_id,
                NetworkAction.OPEN,
                100.0,
                9.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    infeasible_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(operating_before_open, constraints), alternative_limit=2
    ).result
    assert infeasible_res.infeasible
    assert any(
        d.violated_constraint == "multiperiod_state_continuity"
        for d in infeasible_res.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=operating_before_open,
            constraints=constraints,
            solve_result=infeasible_res,
            alternative_limit=None,
            expected_solver_version=infeasible_res.solver_version,
        )
        == ()
    )

    # 2. Positive counterfactual: genuine defer KEEP (notes=("defer_candidate_site",), gm=0, cost=0)
    #    followed by Q1 OPEN is optimal and passes independent validation.
    defer_then_open = {
        site_id: (
            ActionOption(
                site_id,
                NetworkAction.KEEP,
                0.0,
                0.0,
                0.0,
                period_key="2026Q4",
                notes=("defer_candidate_site",),
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                site_id,
                NetworkAction.OPEN,
                100.0,
                9.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    optimal_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(defer_then_open, constraints), alternative_limit=2
    ).result
    assert optimal_res.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in optimal_res.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.OPEN),
    ]
    assert (
        validate_network_plan_solve_result(
            options_by_entity=defer_then_open,
            constraints=constraints,
            solve_result=optimal_res,
            alternative_limit=None,
            expected_solver_version=optimal_res.solver_version,
        )
        == ()
    )


def test_cpsat_objective_exact_precision_prevents_sub_cent_inversion() -> None:
    options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100.004,
                0.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-obj",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.IMPROVE,
                100.006,
                1.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-obj",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                99.996,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-obj",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.IMPROVE,
                100.004,
                1.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-obj",),
            ),
        )
    }
    constraints = NetPlanConstraints(
        max_budget=1.0,
        enforce_multiperiod_sequencing=True,
    )
    res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, constraints), alternative_limit=2
    ).result
    assert res.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in res.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.IMPROVE),
    ]
    assert res.objective_value == 200.008
    assert res.alternatives
    assert [(a.period_key, a.action) for a in res.alternatives[0].actions] == [
        ("2026Q4", NetworkAction.IMPROVE),
        ("2027Q1", NetworkAction.KEEP),
    ]
    assert res.alternatives[0].objective_value == 200.002
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=constraints,
            solve_result=res,
            alternative_limit=None,
            expected_solver_version=res.solver_version,
        )
        == ()
    )


def test_exact_average_risk_boundary_and_overage_in_cpsat_and_validation() -> None:
    # 1. Exact boundary: (0.1 + 0.2) / 2 == 0.15 <= 0.15 -> optimal with exact 0.15.
    boundary_options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100_000.0,
                0.0,
                0.1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-risk",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100_000.0,
                0.0,
                0.2,
                period_key="2027Q1",
                source_snapshot_ids=("snap-risk",),
            ),
        )
    }
    boundary_constraints = NetPlanConstraints(
        max_budget=10.0,
        max_average_risk=0.15,
        enforce_multiperiod_sequencing=True,
    )
    boundary_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(boundary_options, boundary_constraints), alternative_limit=2
    ).result
    assert boundary_res.solver_status == "optimal"
    assert boundary_res.average_risk == 0.15
    assert (
        validate_network_plan_solve_result(
            options_by_entity=boundary_options,
            constraints=boundary_constraints,
            solve_result=boundary_res,
            alternative_limit=None,
            expected_solver_version=boundary_res.solver_version,
        )
        == ()
    )

    # 2. Sub-1e-6 overage: (0.1000004 + 0.1000004) / 2 > 0.1 -> infeasible.
    overage_options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100_000.0,
                0.0,
                0.1000004,
                period_key="2026Q4",
                source_snapshot_ids=("snap-risk",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100_000.0,
                0.0,
                0.1000004,
                period_key="2027Q1",
                source_snapshot_ids=("snap-risk",),
            ),
        )
    }
    overage_constraints = NetPlanConstraints(
        max_budget=10.0,
        max_average_risk=0.1,
        enforce_multiperiod_sequencing=True,
    )
    overage_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(overage_options, overage_constraints), alternative_limit=2
    ).result
    assert overage_res.infeasible
    assert any(
        d.violated_constraint == "max_average_risk"
        for d in overage_res.diagnostics
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=overage_options,
            constraints=overage_constraints,
            solve_result=overage_res,
            alternative_limit=None,
            expected_solver_version=overage_res.solver_version,
        )
        == ()
    )


def test_overlapping_and_mixed_period_keys_are_rejected() -> None:
    overlapping_options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100.0,
                60.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-overlap",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100.0,
                60.0,
                0.0,
                period_key="2026-11",
                source_snapshot_ids=("snap-overlap",),
            ),
        )
    }
    constraints = NetPlanConstraints(
        max_budget=120.0,
        max_budget_by_period={"2026Q4": 60.0},
        enforce_multiperiod_sequencing=True,
    )
    with pytest.raises(production.NetPlanProductionInputError, match="overlapping period_key"):
        production.NetPlanProductionExecutor().execute(
            _multiperiod_scenario(overlapping_options, constraints), alternative_limit=2
        )

    mixed_options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100.0,
                60.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-mixed",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                100.0,
                60.0,
                0.0,
                period_key="P2",
                source_snapshot_ids=("snap-mixed",),
            ),
        )
    }
    with pytest.raises(production.NetPlanProductionInputError, match="mixed calendar and opaque"):
        production.NetPlanProductionExecutor().execute(
            _multiperiod_scenario(mixed_options, NetPlanConstraints(max_budget=120.0)),
            alternative_limit=2,
        )

    with pytest.raises(ValueError, match="overlapping period_key"):
        NetPlanConstraints(
            max_budget=120.0,
            max_budget_by_period={"2026Q4": 60.0, "2026-11": 60.0},
        )


def test_dead_end_final_period_does_not_hang_independent_trajectory_search() -> None:
    options_list: list[ActionOption] = []
    for idx in range(24):
        period = f"P{idx:02d}"
        options_list.extend(
            (
                ActionOption(
                    "STR-A",
                    NetworkAction.KEEP,
                    10.0,
                    1.0,
                    0.0,
                    period_key=period,
                    source_snapshot_ids=("snap-prefix",),
                ),
                ActionOption(
                    "STR-A",
                    NetworkAction.IMPROVE,
                    20.0,
                    1.0,
                    0.0,
                    period_key=period,
                    source_snapshot_ids=("snap-prefix",),
                ),
            )
        )
    options_list.append(
        ActionOption(
            "STR-A",
            NetworkAction.KEEP,
            10.0,
            100.0,
            0.0,
            period_key="P24",
            source_snapshot_ids=("snap-prefix",),
        )
    )
    options = {"STR-A": tuple(options_list)}
    constraints = NetPlanConstraints(
        max_budget=30.0,
        enforce_multiperiod_sequencing=True,
    )
    assert optimizer.build_feasible_candidates(
        options_by_entity=options,
        constraints=constraints,
        risk_penalty=100_000.0,
    ) == []
    res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, constraints), alternative_limit=2
    ).result
    assert res.infeasible
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=constraints,
            solve_result=res,
            alternative_limit=None,
            expected_solver_version=res.solver_version,
        )
        == ()
    )


def test_branching_keep_or_move_preserves_feasible_move_exit_trajectory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    source_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        restoration_cost_estimate=10.0,
    )
    dest_candidate = dataset.candidates_by_id["CND-TXG-CENTRAL-02"]
    post_move_lease = replace(
        source_lease,
        store_id="CND-TXG-CENTRAL-02",
        lease_contract_id="SIM-CNT-POST-MOVE-02",
        lease_expiry_date=date(2028, 12, 31),
        early_termination_penalty=0.0,
        restoration_cost_estimate=5.0,
        break_clause_allowed=True,
        break_notice_months=0,
    )
    options = {
        "STR-KHH-002": (
            ActionOption(
                "STR-KHH-002",
                NetworkAction.KEEP,
                10.0,
                0.0,
                0.0,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "STR-KHH-002",
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2026Q4",
                destination_site_id="CND-TXG-CENTRAL-02",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "STR-KHH-002",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.0,
                period_key="2027Q1",
                capacity_delta=-1,
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }

    for min_actions in ({}, {NetworkAction.MOVE: 1}):
        constraints = NetPlanConstraints(
            max_budget=20.0,
            enforce_lease_admissibility=True,
            enforce_multiperiod_sequencing=True,
            min_action_counts=min_actions,
        )
        repo = InMemoryNetPlanRepository()
        svc = NetPlanService(repository=repo)
        repo.save_scenario(_multiperiod_scenario(options, constraints))
        updated = svc.update_scenario(
            "multiperiod-review",
            store_leases={
                "STR-KHH-002": source_lease,
                "CND-TXG-CENTRAL-02": post_move_lease,
            },
            candidate_leases={"CND-TXG-CENTRAL-02": dest_candidate},
        )
        solved = svc.solve("multiperiod-review", alternative_limit=2)
        assert solved.result.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
        assert solved.result.solver_status == "optimal"
        assert [(a.period_key, a.action) for a in solved.result.selected_actions] == [
            ("2026Q4", NetworkAction.MOVE),
            ("2027Q1", NetworkAction.EXIT),
        ]
        assert solved.result.expected_gross_margin == 100.0
        assert solved.result.budget_usage == 15.0
        if not min_actions:
            assert len(solved.result.alternatives) == 1
            alt = solved.result.alternatives[0]
            assert [(a.period_key, a.action) for a in alt.actions] == [
                ("2026Q4", NetworkAction.KEEP),
                ("2027Q1", NetworkAction.EXIT),
            ]
            assert alt.expected_gross_margin == 10.0
            assert alt.budget_usage == 10.0
        else:
            assert solved.result.alternatives == ()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=updated.options_by_entity,
                constraints=constraints,
                solve_result=solved.result,
                alternative_limit=None,
                expected_solver_version=solved.result.solver_version,
            )
            == ()
        )

    # Lease strip and re-evaluation roundtrip remains idempotent with site-conditioned exits.
    stripped_scenario = svc.update_scenario(
        "multiperiod-review",
        constraints=replace(constraints, enforce_lease_admissibility=False),
    )
    assert len(stripped_scenario.options_by_entity["STR-KHH-002"]) == 3
    assert all(
        opt.lease_admissibility is None
        for opt in stripped_scenario.options_by_entity["STR-KHH-002"]
    )
    re_enabled = svc.update_scenario(
        "multiperiod-review",
        constraints=constraints,
        store_leases={
            "STR-KHH-002": source_lease,
            "CND-TXG-CENTRAL-02": post_move_lease,
        },
        candidate_leases={"CND-TXG-CENTRAL-02": dest_candidate},
    )
    assert len(re_enabled.options_by_entity["STR-KHH-002"]) == 4


def test_bilateral_lease_id_mismatches_rejected_across_mapping_checker_and_solver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    source_lease = dataset.stores_by_id["STR-KHH-002"]
    txg_candidate = dataset.candidates_by_id["CND-TXG-CENTRAL-02"]
    expired_dest = "CND-KHH-EXPIRED-03"

    constraints = NetPlanConstraints(
        max_budget=20.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    options = {
        "STR-KHH-002": (
            ActionOption(
                "STR-KHH-002",
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2026Q4",
                destination_site_id=expired_dest,
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "STR-KHH-002",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.0,
                period_key="2027Q1",
                capacity_delta=-1,
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)
    repo.save_scenario(_multiperiod_scenario(options, constraints))

    with pytest.raises(ValueError, match="candidate_leases key"):
        svc.update_scenario(
            "multiperiod-review",
            store_leases={"STR-KHH-002": source_lease},
            candidate_leases={expired_dest: txg_candidate},
        )
    with pytest.raises(ValueError, match="store_leases key"):
        svc.update_scenario(
            "multiperiod-review",
            store_leases={"STR-OTHER": source_lease},
            candidate_leases={"CND-TXG-CENTRAL-02": txg_candidate},
        )

    checker = LeaseAdmissibilityChecker()
    with pytest.raises(ValueError, match="does not match expected entity_id"):
        checker.evaluate_existing_store(
            source_lease,
            NetworkAction.KEEP,
            evaluation_date=date(2026, 10, 1),
            horizon_end=date(2026, 12, 31),
            entity_id="STR-OTHER",
        )
    with pytest.raises(ValueError, match="does not match expected entity_id"):
        checker.evaluate_candidate_site(
            txg_candidate,
            evaluation_date=date(2026, 10, 1),
            horizon_end=date(2026, 12, 31),
            entity_id=expired_dest,
        )
    with pytest.raises(ValueError, match="does not match expected destination"):
        checker.evaluate_move(
            source_lease,
            txg_candidate,
            evaluation_date=date(2026, 10, 1),
            horizon_end=date(2026, 12, 31),
            entity_id=f"STR-KHH-002 -> {expired_dest}",
        )
    with pytest.raises(ValueError, match="MOVE entity_id must have"):
        checker.evaluate_move(
            source_lease,
            txg_candidate,
            evaluation_date=date(2026, 10, 1),
            horizon_end=date(2026, 12, 31),
            entity_id="STR-KHH-002",
        )

    valid_eval = checker.evaluate_move(
        source_lease,
        txg_candidate,
        evaluation_date=date(2026, 10, 1),
        horizon_end=date(2026, 12, 31),
        entity_id="STR-KHH-002 -> CND-TXG-CENTRAL-02",
    )
    forged_no_arrow = replace(valid_eval, entity_id="STR-KHH-002")
    forged_wrong_action = LeaseAdmissibilityResult(
        entity_id="STR-KHH-002 -> CND-KHH-EXPIRED-03",
        action=NetworkAction.KEEP,
        status=LeaseAdmissibilityStatus.FEASIBLE,
        fail_closed_triggered=False,
        adjusted_budget_cost=10.0,
        overlap_window_days=0,
        reason="forged",
        evidence_snapshot_id="sim-forged",
        is_simulated=True,
    )
    for forged in (valid_eval, forged_no_arrow, forged_wrong_action):
        tampered_move = replace(options["STR-KHH-002"][0], lease_admissibility=forged)
        assert not optimizer._option_is_lease_admissible(tampered_move, constraints)

    exit_eval = checker.evaluate_existing_store(
        source_lease,
        NetworkAction.EXIT,
        evaluation_date=date(2027, 1, 1),
        horizon_end=date(2027, 3, 31),
        entity_id="STR-KHH-002",
    )
    tampered_options = {
        "STR-KHH-002": (
            replace(options["STR-KHH-002"][0], lease_admissibility=valid_eval),
            replace(options["STR-KHH-002"][1], lease_admissibility=exit_eval),
        )
    }
    tampered_repo = InMemoryNetPlanRepository()
    tampered_svc = NetPlanService(repository=tampered_repo)
    tampered_repo.save_scenario(_multiperiod_scenario(tampered_options, constraints))
    tampered_solve = tampered_svc.solve("multiperiod-review", alternative_limit=2)
    assert tampered_solve.result.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
    assert tampered_solve.result.infeasible
    assert (
        validate_network_plan_solve_result(
            options_by_entity=tampered_options,
            constraints=constraints,
            solve_result=tampered_solve.result,
            alternative_limit=None,
            expected_solver_version=tampered_solve.result.solver_version,
        )
        == ()
    )


def test_create_scenario_preserves_decimal_gross_margin_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)
    scenario = svc.create_scenario(
        tenant_id="tenant-decimal",
        scenario_name="decimal-precision",
        planning_horizon="2026Q4",
        constraints={"max_budget": 100.0},
        existing_stores=(
            {
                "store_id": "A",
                "baseline_gross_margin": 100.1,
                "improve_gross_margin_uplift": 0.1,
                "source_snapshot_ids": ["sim"],
            },
        ),
        correlation_id="corr-decimal",
    )
    improve_opt = next(
        opt for opt in scenario.options_by_entity["A"] if opt.action is NetworkAction.IMPROVE
    )
    assert improve_opt.expected_gross_margin == 100.2
    solved = svc.solve(scenario.scenario_id, alternative_limit=2)
    assert solved.result.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
    assert solved.result.solver_status == "optimal"
    assert solved.result.expected_gross_margin == 100.1
    assert (
        validate_network_plan_solve_result(
            options_by_entity=scenario.options_by_entity,
            constraints=scenario.constraints,
            solve_result=solved.result,
            alternative_limit=None,
            expected_solver_version=solved.result.solver_version,
        )
        == ()
    )

    equal_risk = svc.create_scenario(
        tenant_id="tenant-decimal",
        scenario_name="decimal-precision-equal-risk",
        planning_horizon="2026Q4",
        constraints={"max_budget": 100.0},
        existing_stores=(
            {
                "store_id": "A",
                "baseline_gross_margin": 100.1,
                "improve_gross_margin_uplift": 0.1,
                "keep_risk": 0.0,
                "improve_risk": 0.0,
                "source_snapshot_ids": ["sim"],
            },
        ),
        correlation_id="corr-decimal-equal-risk",
    )
    solved_equal = svc.solve(equal_risk.scenario_id, alternative_limit=2)
    assert solved_equal.result.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
    assert solved_equal.result.solver_status == "optimal"
    assert solved_equal.result.expected_gross_margin == 100.2
    assert (
        validate_network_plan_solve_result(
            options_by_entity=equal_risk.options_by_entity,
            constraints=equal_risk.constraints,
            solve_result=solved_equal.result,
            alternative_limit=None,
            expected_solver_version=solved_equal.result.solver_version,
        )
        == ()
    )


def test_create_scenario_preserves_multiperiod_inputs_and_rejects_invalid_period_cap_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)
    scenario = svc.create_scenario(
        tenant_id="tenant-mp",
        scenario_name="multiperiod-create",
        planning_horizon="2026-10-01..2027-03-31",
        constraints={
            "max_budget": 100.0,
            "enforce_multiperiod_sequencing": True,
        },
        existing_stores=(
            {
                "store_id": "A",
                "period_key": "2026Q4",
                "baseline_gross_margin": 100.0,
                "source_snapshot_ids": ["snap-q4"],
            },
            {
                "store_id": "A",
                "period_key": "2027Q1",
                "baseline_gross_margin": 200.0,
                "source_snapshot_ids": ["snap-q1"],
            },
        ),
        candidate_sites=(
            {
                "candidate_site_id": "CND-1",
                "period_key": "2026Q4",
                "expected_gross_margin": 50.0,
                "open_cost": 5.0,
                "risk_score": 0.1,
                "source_snapshot_ids": ["snap-cnd-q4"],
            },
            {
                "candidate_site_id": "CND-1",
                "period_key": "2027Q1",
                "expected_gross_margin": 80.0,
                "open_cost": 5.0,
                "risk_score": 0.1,
                "source_snapshot_ids": ["snap-cnd-q1"],
            },
        ),
        correlation_id="corr-mp-create",
    )
    a_options = scenario.options_by_entity["A"]
    assert len(a_options) == 8
    assert [opt.period_key for opt in a_options] == ["2026Q4"] * 4 + ["2027Q1"] * 4
    assert all(opt.source_snapshot_ids == ("snap-q4",) for opt in a_options[:4])
    assert all(opt.source_snapshot_ids == ("snap-q1",) for opt in a_options[4:])
    c_options = scenario.options_by_entity["CND-1"]
    assert len(c_options) == 4
    assert [opt.period_key for opt in c_options] == ["2026Q4"] * 2 + ["2027Q1"] * 2

    solved = svc.solve(scenario.scenario_id, alternative_limit=2)
    assert solved.result.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
    assert solved.result.solver_status == "optimal"
    assert (
        validate_network_plan_solve_result(
            options_by_entity=scenario.options_by_entity,
            constraints=scenario.constraints,
            solve_result=solved.result,
            alternative_limit=None,
            expected_solver_version=solved.result.solver_version,
        )
        == ()
    )

    for field_name in (
        "max_budget_by_period",
        "max_construction_days_by_period",
        "max_equipment_units_by_period",
        "max_labour_headcount_by_period",
    ):
        for bad_value in ({"2026Q4": None}, False, [], 0, {123: 10.0}):
            with pytest.raises(ValueError):
                NetPlanConstraints.from_mapping(
                    {"max_budget": 100.0, field_name: bad_value}
                )


def test_multiperiod_destination_site_exclusivity_diagnosis_surfaces_site_conflict() -> None:
    options = {
        entity_id: (
            ActionOption(
                entity_id,
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2026Q4",
                destination_site_id="S",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                entity_id,
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
        for entity_id in ("A", "B")
    }
    constraints = NetPlanConstraints(
        max_budget=20.0,
        enforce_multiperiod_sequencing=True,
        enforce_lease_admissibility=False,
    )
    res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, constraints), alternative_limit=2
    ).result
    assert res.infeasible
    exclusivity = [
        diag
        for diag in res.diagnostics
        if diag.violated_constraint == "destination_site_exclusivity"
    ]
    assert len(exclusivity) == 1
    assert exclusivity[0].affected_stores == ("A", "B")
    assert "S" in exclusivity[0].required_relaxation
    assert all(diag.violated_constraint != "combined_constraints" for diag in res.diagnostics)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=constraints,
            solve_result=res,
            alternative_limit=None,
            expected_solver_version=res.solver_version,
        )
        == ()
    )


def test_partial_and_full_update_scenario_preserve_mixed_candidate_store_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)

    q4_candidate = {
        "candidate_site_id": "C",
        "period_key": "2026Q4",
        "expected_gross_margin": 100.0,
        "open_cost": 0.0,
        "risk_score": 0.0,
        "source_snapshot_ids": ["s4"],
    }
    q1_store = {
        "store_id": "C",
        "period_key": "2027Q1",
        "baseline_gross_margin": 200.0,
        "keep_risk": 0.0,
        "source_snapshot_ids": ["s1"],
    }
    created = svc.create_scenario(
        tenant_id="tenant-mixed",
        scenario_name="mixed-lifecycle",
        planning_horizon="2026-10-01..2027-03-31",
        constraints={"max_budget": 100.0, "enforce_multiperiod_sequencing": True},
        existing_stores=(q1_store,),
        candidate_sites=(q4_candidate,),
        correlation_id="corr-mixed-create",
    )
    solved_initial = svc.solve(created.scenario_id, alternative_limit=2)
    assert solved_initial.result.solver_status == "optimal"
    assert solved_initial.result.expected_gross_margin == 300.0
    assert [a.action for a in solved_initial.result.selected_actions] == [
        NetworkAction.OPEN,
        NetworkAction.KEEP,
    ]
    assert (
        validate_network_plan_solve_result(
            options_by_entity=created.options_by_entity,
            constraints=created.constraints,
            solve_result=solved_initial.result,
            alternative_limit=None,
            expected_solver_version=solved_initial.result.solver_version,
        )
        == ()
    )

    # Partial update on existing_stores only must preserve Q4 candidate options and update Q1 store.
    q1_store_edited = {
        "store_id": "C",
        "period_key": "2027Q1",
        "baseline_gross_margin": 500.0,
        "keep_risk": 0.0,
        "source_snapshot_ids": ["s1-edited"],
    }
    partial = svc.update_scenario(
        created.scenario_id,
        existing_stores=(q1_store_edited,),
    )
    assert len(partial.options_by_entity["C"]) == 6
    assert [opt.period_key for opt in partial.options_by_entity["C"]] == [
        "2027Q1",
        "2027Q1",
        "2027Q1",
        "2027Q1",
        "2026Q4",
        "2026Q4",
    ]
    assert partial.options_by_entity["C"][0].expected_gross_margin == 500.0
    assert partial.options_by_entity["C"][0].source_snapshot_ids == ("s1-edited",)
    solved_partial = svc.solve(created.scenario_id, alternative_limit=2)
    assert solved_partial.result.solver_status == "optimal"
    assert solved_partial.result.expected_gross_margin == 600.0
    assert [a.action for a in solved_partial.result.selected_actions] == [
        NetworkAction.OPEN,
        NetworkAction.KEEP,
    ]
    assert (
        validate_network_plan_solve_result(
            options_by_entity=partial.options_by_entity,
            constraints=partial.constraints,
            solve_result=solved_partial.result,
            alternative_limit=None,
            expected_solver_version=solved_partial.result.solver_version,
        )
        == ()
    )

    # Full update supplying both existing_stores and candidate_sites must preserve both periods.
    full = svc.update_scenario(
        created.scenario_id,
        existing_stores=(q1_store,),
        candidate_sites=(q4_candidate,),
    )
    assert len(full.options_by_entity["C"]) == 6
    solved_full = svc.solve(created.scenario_id, alternative_limit=2)
    assert solved_full.result.solver_status == "optimal"
    assert solved_full.result.expected_gross_margin == 300.0

    # Unsupported mixed combinations (same period or existing before candidate) must fail closed.
    with pytest.raises(ValueError, match="both candidate_sites and existing_stores"):
        svc.create_scenario(
            tenant_id="tenant-mixed",
            scenario_name="mixed-overlap",
            planning_horizon="2026-10-01..2027-03-31",
            constraints={"max_budget": 100.0, "enforce_multiperiod_sequencing": True},
            existing_stores=(
                {
                    "store_id": "C",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 200.0,
                    "source_snapshot_ids": ["s4"],
                },
            ),
            candidate_sites=(q4_candidate,),
            correlation_id="corr-mixed-overlap",
        )
    with pytest.raises(ValueError, match="cannot transition from existing store"):
        svc.update_scenario(
            created.scenario_id,
            existing_stores=(
                {
                    "store_id": "C",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 200.0,
                    "source_snapshot_ids": ["s4"],
                },
            ),
            candidate_sites=(
                {
                    "candidate_site_id": "C",
                    "period_key": "2027Q1",
                    "expected_gross_margin": 100.0,
                    "open_cost": 0.0,
                    "risk_score": 0.0,
                    "source_snapshot_ids": ["s1"],
                },
            ),
        )


def test_per_action_resource_wiring_and_horizon_validation_without_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    svc = NetPlanService(repository=repo)

    for cap_field, attr in (
        ("max_construction_days_by_period", "construction_days"),
        ("max_equipment_units_by_period", "equipment_units"),
        ("max_labour_headcount_by_period", "labour_headcount"),
    ):
        scenario = svc.create_scenario(
            tenant_id="tenant-res",
            scenario_name=f"resource-{attr}",
            planning_horizon="2026-10-01..2027-03-31",
            constraints={
                "max_budget": 100.0,
                "enforce_multiperiod_sequencing": True,
                cap_field: {"2026Q4": 10.0},
            },
            existing_stores=(
                {
                    "store_id": "A",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 100.0,
                    "keep_risk": 0.0,
                    "improve_risk": 0.0,
                    "move_risk": 0.0,
                    "exit_risk": 0.0,
                    f"keep_{attr}": 1.0,
                    f"improve_{attr}": 1.0,
                    f"move_{attr}": 1.0,
                    f"exit_{attr}": 1.0,
                    "source_snapshot_ids": ["s4"],
                },
                {
                    "store_id": "A",
                    "period_key": "2027Q1",
                    "baseline_gross_margin": 100.0,
                    "keep_risk": 0.0,
                    "improve_risk": 0.0,
                    "move_risk": 0.0,
                    "exit_risk": 0.0,
                    attr: {"KEEP": 1.0, "IMPROVE": 1.0, "MOVE": 1.0, "EXIT": 1.0},
                    "source_snapshot_ids": ["s1"],
                },
            ),
            correlation_id=f"corr-{attr}",
        )
        assert all(getattr(opt, attr) == 1.0 for opt in scenario.options_by_entity["A"])
        solved = svc.solve(scenario.scenario_id, alternative_limit=2)
        assert solved.result.solver_status == "optimal"
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=scenario.constraints,
                solve_result=solved.result,
                alternative_limit=None,
                expected_solver_version=solved.result.solver_version,
            )
            == ()
        )

    # Ambiguous un-actioned scalar resource key must be rejected rather than defaulted or ignored.
    with pytest.raises(ValueError, match="per-action mapping"):
        svc.create_scenario(
            tenant_id="tenant-res",
            scenario_name="resource-scalar-rejected",
            planning_horizon="2026Q4",
            constraints={"max_budget": 100.0},
            existing_stores=(
                {
                    "store_id": "A",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 100.0,
                    "construction_days": 1.0,
                    "source_snapshot_ids": ["s4"],
                },
            ),
            correlation_id="corr-scalar",
        )

    # Omitted per-action resources remain None and fail closed when a cap is active.
    partial_res = svc.create_scenario(
        tenant_id="tenant-res",
        scenario_name="resource-missing-action",
        planning_horizon="2026Q4",
        constraints={"max_budget": 100.0, "max_construction_days": 10.0},
        existing_stores=(
            {
                "store_id": "A",
                "period_key": "2026Q4",
                "baseline_gross_margin": 100.0,
                "keep_construction_days": 1.0,
                "source_snapshot_ids": ["s4"],
            },
        ),
        correlation_id="corr-partial-res",
    )
    assert partial_res.options_by_entity["A"][0].construction_days == 1.0
    assert partial_res.options_by_entity["A"][1].construction_days is None
    with pytest.raises(production.NetPlanProductionInputError, match="construction_days"):
        svc.solve(partial_res.scenario_id, alternative_limit=2)

    # Calendar period outside planning_horizon must fail closed even with lease disabled.
    with pytest.raises(ValueError, match="outside planning_horizon"):
        svc.create_scenario(
            tenant_id="tenant-res",
            scenario_name="horizon-oob",
            planning_horizon="2026Q4",
            constraints={"max_budget": 100.0, "enforce_multiperiod_sequencing": True},
            existing_stores=(
                {
                    "store_id": "A",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 200.0,
                    "source_snapshot_ids": ["s4"],
                },
                {
                    "store_id": "A",
                    "period_key": "2027Q1",
                    "baseline_gross_margin": 200.0,
                    "source_snapshot_ids": ["s1"],
                },
            ),
            correlation_id="corr-horizon-oob",
        )

    valid_mp = svc.create_scenario(
        tenant_id="tenant-res",
        scenario_name="horizon-shrink-rejected",
        planning_horizon="2026-10-01..2027-03-31",
        constraints={"max_budget": 100.0, "enforce_multiperiod_sequencing": True},
        existing_stores=(
            {
                "store_id": "A",
                "period_key": "2026Q4",
                "baseline_gross_margin": 200.0,
                "source_snapshot_ids": ["s4"],
            },
            {
                "store_id": "A",
                "period_key": "2027Q1",
                "baseline_gross_margin": 200.0,
                "source_snapshot_ids": ["s1"],
            },
        ),
        correlation_id="corr-horizon-valid",
    )
    with pytest.raises(ValueError, match="outside planning_horizon"):
        svc.update_scenario(valid_mp.scenario_id, planning_horizon="2026Q4")


def test_post_exit_empty_periods_do_not_dilute_average_risk_or_objective() -> None:
    options = {
        "A": (
            ActionOption(
                "A",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.8,
                capacity_delta=-1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "A",
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    tight_constraints = NetPlanConstraints(
        max_budget=100.0,
        max_average_risk=0.5,
        enforce_multiperiod_sequencing=True,
    )
    res_inf = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, tight_constraints), alternative_limit=2
    ).result
    assert res_inf.infeasible
    assert any(d.violated_constraint == "max_average_risk" for d in res_inf.diagnostics)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=tight_constraints,
            solve_result=res_inf,
            alternative_limit=None,
            expected_solver_version=res_inf.solver_version,
        )
        == ()
    )

    relaxed_constraints = NetPlanConstraints(
        max_budget=100.0,
        max_average_risk=0.8,
        enforce_multiperiod_sequencing=True,
    )
    res_opt = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(options, relaxed_constraints), alternative_limit=2
    ).result
    assert res_opt.solver_status == "optimal"
    assert res_opt.average_risk == 0.8
    assert res_opt.objective_value == -80_000.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=relaxed_constraints,
            solve_result=res_opt,
            alternative_limit=None,
            expected_solver_version=res_opt.solver_version,
        )
        == ()
    )

    # Multi-option branch where early EXIT (k=1) competes against KEEP->KEEP (k=2).
    branching_options = {
        "A": (
            ActionOption(
                "A",
                NetworkAction.KEEP,
                0.0,
                0.0,
                0.1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "A",
                NetworkAction.EXIT,
                0.0,
                0.0,
                0.6,
                capacity_delta=-1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "A",
                NetworkAction.KEEP,
                20_000.0,
                0.0,
                0.1,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    branching_constraints = NetPlanConstraints(
        max_budget=100.0,
        max_average_risk=0.5,
        enforce_multiperiod_sequencing=True,
    )
    branching_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(branching_options, branching_constraints), alternative_limit=2
    ).result
    assert branching_res.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in branching_res.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.KEEP),
    ]
    assert branching_res.average_risk == 0.1
    assert branching_res.objective_value == 10_000.0
    # Q4 EXIT alone has average_risk=0.6 > max_average_risk=0.5 and must NOT appear as an alternative.
    assert branching_res.alternatives == ()
    assert (
        validate_network_plan_solve_result(
            options_by_entity=branching_options,
            constraints=branching_constraints,
            solve_result=branching_res,
            alternative_limit=None,
            expected_solver_version=branching_res.solver_version,
        )
        == ()
    )

    # When ceiling allows EXIT (0.6), EXIT appears as a valid alternative with exact risk=0.6.
    branching_relaxed = NetPlanConstraints(
        max_budget=100.0,
        max_average_risk=0.6,
        enforce_multiperiod_sequencing=True,
    )
    branching_relaxed_res = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(branching_options, branching_relaxed), alternative_limit=2
    ).result
    assert branching_relaxed_res.solver_status == "optimal"
    assert len(branching_relaxed_res.alternatives) == 1
    assert branching_relaxed_res.alternatives[0].average_risk == 0.6
    assert branching_relaxed_res.alternatives[0].objective_value == -60_000.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=branching_options,
            constraints=branching_relaxed,
            solve_result=branching_relaxed_res,
            alternative_limit=None,
            expected_solver_version=branching_relaxed_res.solver_version,
        )
        == ()
    )


def test_duplicate_normalized_lease_keys_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = _pilot_lease_dataset()
    expired_key = "CND-KHH-EXPIRED-03"
    expired_terms = dataset.candidates_by_id[expired_key]
    override_terms = replace(
        expired_terms,
        signing_deadline=date(2026, 10, 20),
        security_deposit=0.0,
    )
    options = {
        expired_key: (
            ActionOption(
                expired_key,
                NetworkAction.OPEN,
                100.0,
                0.0,
                0.1,
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                expired_key,
                NetworkAction.OPEN,
                100.0,
                0.0,
                0.1,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    for first_key, first_val, second_key, second_val in (
        (expired_key, expired_terms, f" {expired_key}", override_terms),
        (f" {expired_key}", override_terms, expired_key, expired_terms),
    ):
        with pytest.raises(ValueError, match="duplicate key after normalization"):
            apply_lease_admissibility_to_options(
                options,
                candidate_leases={first_key: first_val, second_key: second_val},
                planning_horizon="2026-10-01..2027-03-31",
            )

    store_key = "STR-KHH-002"
    store_contract = dataset.stores_by_id[store_key]
    with pytest.raises(ValueError, match="duplicate key after normalization"):
        apply_lease_admissibility_to_options(
            {
                store_key: (
                    ActionOption(
                        store_key,
                        NetworkAction.KEEP,
                        100.0,
                        0.0,
                        0.1,
                        period_key="2026Q4",
                        source_snapshot_ids=("snap-q4",),
                    ),
                )
            },
            store_leases={store_key: store_contract, f" {store_key}": store_contract},
            planning_horizon="2026Q4",
        )


def test_infeasibility_diagnostics_surface_dilution_zone_and_single_entity_move_conflicts() -> None:
    dilution_options = {
        entity_id: (
            ActionOption(
                entity_id,
                NetworkAction.OPEN,
                100.0,
                0.0,
                0.0,
                dilution_zone_id="z",
                period_key="2026Q4",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                entity_id,
                NetworkAction.KEEP,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                source_snapshot_ids=("snap-q1",),
            ),
        )
        for entity_id in ("A", "B")
    }
    dilution_tight = NetPlanConstraints(
        max_budget=100.0,
        max_open_per_dilution_zone=1,
        enforce_multiperiod_sequencing=True,
    )
    dilution_inf = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(dilution_options, dilution_tight), alternative_limit=2
    ).result
    assert dilution_inf.infeasible
    zone_diags = [
        d for d in dilution_inf.diagnostics if d.violated_constraint == "max_open_per_dilution_zone.z"
    ]
    assert len(zone_diags) == 1
    assert zone_diags[0].affected_stores == ("A", "B")
    assert all(d.violated_constraint != "combined_constraints" for d in dilution_inf.diagnostics)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=dilution_options,
            constraints=dilution_tight,
            solve_result=dilution_inf,
            alternative_limit=None,
            expected_solver_version=dilution_inf.solver_version,
        )
        == ()
    )

    dilution_relaxed = NetPlanConstraints(
        max_budget=100.0,
        max_open_per_dilution_zone=2,
        enforce_multiperiod_sequencing=True,
    )
    dilution_opt = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(dilution_options, dilution_relaxed), alternative_limit=2
    ).result
    assert dilution_opt.solver_status == "optimal"
    assert dilution_opt.expected_gross_margin == 400.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=dilution_options,
            constraints=dilution_relaxed,
            solve_result=dilution_opt,
            alternative_limit=None,
            expected_solver_version=dilution_opt.solver_version,
        )
        == ()
    )

    single_entity_move = {
        "A": (
            ActionOption(
                "A",
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2026Q4",
                destination_site_id="S",
                source_snapshot_ids=("snap-q4",),
            ),
            ActionOption(
                "A",
                NetworkAction.MOVE,
                100.0,
                0.0,
                0.0,
                period_key="2027Q1",
                destination_site_id="S",
                source_snapshot_ids=("snap-q1",),
            ),
        )
    }
    move_constraints = NetPlanConstraints(
        max_budget=100.0,
        enforce_multiperiod_sequencing=True,
    )
    move_inf = production.NetPlanProductionExecutor().execute(
        _multiperiod_scenario(single_entity_move, move_constraints), alternative_limit=2
    ).result
    assert move_inf.infeasible
    move_diags = [
        d for d in move_inf.diagnostics if d.violated_constraint == "destination_site_exclusivity"
    ]
    assert len(move_diags) == 1
    assert move_diags[0].affected_stores == ("A",)
    assert "S" in move_diags[0].required_relaxation
    assert all(d.violated_constraint != "combined_constraints" for d in move_inf.diagnostics)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=single_entity_move,
            constraints=move_constraints,
            solve_result=move_inf,
            alternative_limit=None,
            expected_solver_version=move_inf.solver_version,
        )
        == ()
    )


def test_huge_integer_constraint_inputs_raise_value_error_not_overflow() -> None:
    with pytest.raises(ValueError, match="finite number"):
        NetPlanConstraints.from_mapping(
            {"max_budget": 100.0, "max_budget_by_period": {"2026Q4": 10**400}}
        )
    with pytest.raises(ValueError, match="finite number"):
        NetPlanConstraints.from_mapping({"max_budget": 10**400})
    with pytest.raises(ValueError, match="finite number"):
        NetPlanConstraints.from_mapping(
            {"max_budget": 100.0, "max_construction_days_by_period": {"2026Q4": 10**400}}
        )


def test_multiperiod_canonical_order_replays_identical_primary_and_alternatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    def _store_rows(store_id: str) -> list[dict[str, object]]:
        return [
            {
                "store_id": store_id,
                "period_key": "2026Q4",
                "baseline_gross_margin": 100.0,
                "improve_gross_margin_uplift": 50.0,
                "improve_cost": 1.0,
                "keep_risk": 0.0,
                "improve_risk": 0.0,
                "source_snapshot_ids": [f"sim-{store_id}-2026Q4"],
            },
            {
                "store_id": store_id,
                "period_key": "2027Q1",
                "baseline_gross_margin": 100.0,
                "improve_gross_margin_uplift": 0.0,
                "improve_cost": 1.0,
                "keep_risk": 0.0,
                "improve_risk": 0.0,
                "source_snapshot_ids": [f"sim-{store_id}-2027Q1"],
            },
        ]

    a_q4, a_q1 = _store_rows("A")
    b_q4, b_q1 = _store_rows("B")
    orderings = (
        [a_q4, a_q1, b_q4, b_q1],
        [b_q4, b_q1, a_q4, a_q1],
        [b_q4, a_q4, b_q1, a_q1],
    )
    constraints = NetPlanConstraints(
        max_budget=1.0,
        enforce_multiperiod_sequencing=True,
    )
    solves = []
    for existing_stores in orderings:
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scenario = service.create_scenario(
            tenant_id="tenant-replay",
            scenario_name="canonical-order-replay",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=existing_stores,
            correlation_id="corr-replay",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        assert solve.result.solver_status == "optimal"
        assert solve.result.objective_value == 450.0
        assert len(solve.result.alternatives) == 2
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        solves.append(solve)

    baseline = solves[0]
    for other in solves[1:]:
        assert other.problem_hash == baseline.problem_hash
        assert other.result.selected_actions == baseline.result.selected_actions
        assert other.result.alternatives == baseline.result.alternatives
        assert other.result.to_dict() == baseline.result.to_dict()

    # Reversed dict insertion orders in constraints must also replay identically.
    constraints_fwd = NetPlanConstraints(
        max_budget=1.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 1.0, "2027Q1": 1.0},
        min_action_counts={NetworkAction.IMPROVE: 1, NetworkAction.KEEP: 2},
        max_action_counts={NetworkAction.EXIT: 0, NetworkAction.IMPROVE: 2},
    )
    constraints_rev = NetPlanConstraints(
        max_budget=1.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2027Q1": 1.0, "2026Q4": 1.0},
        min_action_counts={NetworkAction.KEEP: 2, NetworkAction.IMPROVE: 1},
        max_action_counts={NetworkAction.IMPROVE: 2, NetworkAction.EXIT: 0},
    )
    dict_solves = []
    for c_order, store_order in (
        (constraints_fwd, [a_q4, a_q1, b_q4, b_q1]),
        (constraints_rev, [b_q4, b_q1, a_q4, a_q1]),
    ):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scenario = service.create_scenario(
            tenant_id="tenant-replay-dicts",
            scenario_name="canonical-dict-order",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=c_order,
            existing_stores=store_order,
            correlation_id="corr-replay-dicts",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=c_order,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        dict_solves.append(solve)

    assert dict_solves[0].problem_hash == dict_solves[1].problem_hash
    assert dict_solves[0].result.to_dict() == dict_solves[1].result.to_dict()


def test_candidate_cannot_defer_after_open_and_requires_operating_store_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    site_id = "CND-TXG-CENTRAL-02"
    pilot_terms = dataset.candidates_by_id[site_id]
    valid_store_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        store_id=site_id,
        lease_expiry_date=date(2028, 12, 31),
        alteration_permitted=True,
        landlord_consent_status=LandlordConsentStatus.APPROVED,
    )

    def _run_service(
        *,
        existing_stores: list[dict[str, object]],
        candidate_sites: list[dict[str, object]],
        constraints: NetPlanConstraints,
        store_leases: dict[str, object],
        candidate_leases: dict[str, object],
        planning_horizon: str = "2026-10-01..2027-03-31",
    ):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scenario = service.create_scenario(
            tenant_id="tenant-post-open",
            scenario_name="post-open-defer-guard",
            planning_horizon=planning_horizon,
            constraints=constraints,
            existing_stores=existing_stores,
            candidate_sites=candidate_sites,
            store_leases=store_leases,
            candidate_leases=candidate_leases,
            correlation_id="corr-post-open",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scenario, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        mip_res = planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )
        return scenario, solve, mip_res

    # Case A: Exact review #6 counterexample -- candidate_sites in Q4 + Q1 with
    # Q1 signing deadline expired and store_leases={}. Post-OPEN defer must be
    # forbidden, making OPEN in Q4 unable to continue into Q1 -> INFEASIBLE.
    constraints_a = NetPlanConstraints(
        max_budget=10.0,
        max_average_risk=0.5,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.OPEN: 1},
    )
    cand_q4_q1 = [
        {
            "candidate_site_id": site_id,
            "period_key": period_key,
            "expected_gross_margin": 100_000.0,
            "open_cost": 10.0,
            "risk_score": 0.8,
            "source_snapshot_ids": [f"sim-{period_key}"],
        }
        for period_key in ("2026Q4", "2027Q1")
    ]
    _scn_a, solve_a, mip_a = _run_service(
        existing_stores=[],
        candidate_sites=cand_q4_q1,
        constraints=constraints_a,
        store_leases={},
        candidate_leases={site_id: pilot_terms},
    )
    assert solve_a.result.infeasible is True
    assert mip_a.infeasible is True
    assert any(
        d.violated_constraint == "min_action_counts.OPEN"
        for d in solve_a.result.diagnostics
    )

    # Case B: Post-OPEN operating actions supplied for Q1, but store_leases={}
    # must fail closed with DIAG_LEASE_INADMISSIBLE.
    cand_q4_only = [
        {
            "candidate_site_id": site_id,
            "period_key": "2026Q4",
            "expected_gross_margin": 100_000.0,
            "open_cost": 10.0,
            "risk_score": 0.8,
            "source_snapshot_ids": ["sim-2026Q4"],
        }
    ]
    store_q1_high_risk = [
        {
            "store_id": site_id,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.8,
            "improve_risk": 0.8,
            "move_risk": 0.8,
            "exit_risk": 0.8,
            "source_snapshot_ids": ["sim-2027Q1"],
        }
    ]
    _scn_b, solve_b, mip_b = _run_service(
        existing_stores=store_q1_high_risk,
        candidate_sites=cand_q4_only,
        constraints=constraints_a,
        store_leases={},
        candidate_leases={site_id: pilot_terms},
    )
    assert solve_b.result.infeasible is True
    assert mip_b.infeasible is True
    assert any(
        d.violated_constraint == "DIAG_LEASE_INADMISSIBLE"
        for d in solve_b.result.diagnostics
    )

    # Case C1: Valid store_leases supplied, high operating risk (0.8) exceeds
    # max_average_risk=0.5 -> INFEASIBLE (no defer risk dilution).
    _scn_c1, solve_c1, mip_c1 = _run_service(
        existing_stores=store_q1_high_risk,
        candidate_sites=cand_q4_only,
        constraints=constraints_a,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
    )
    assert solve_c1.result.infeasible is True
    assert mip_c1.infeasible is True
    assert any(
        d.violated_constraint == "max_average_risk"
        for d in solve_c1.result.diagnostics
    )

    # Case C2: Valid store_leases with low operating risk -> OPTIMAL, Q1 uses
    # real operating action with store lease provenance (never defer_candidate_site).
    store_q1_low_risk = [
        {
            "store_id": site_id,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "improve_gross_margin_uplift": 10_000.0,
            "improve_cost": 0.0,
            "keep_risk": 0.2,
            "improve_risk": 0.25,
            "exit_risk": 0.1,
            "source_snapshot_ids": ["sim-2027Q1"],
        }
    ]
    constraints_c2 = NetPlanConstraints(
        max_budget=10.0,
        max_average_risk=0.55,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.OPEN: 1},
    )
    _scn_c2, solve_c2, mip_c2 = _run_service(
        existing_stores=store_q1_low_risk,
        candidate_sites=cand_q4_only,
        constraints=constraints_c2,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
    )
    assert solve_c2.result.solver_status == "optimal"
    assert mip_c2.solver_status == "optimal"
    assert solve_c2.result.selected_actions == mip_c2.selected_actions
    assert [(a.period_key, a.action) for a in solve_c2.result.selected_actions] == [
        ("2026Q4", NetworkAction.OPEN),
        ("2027Q1", NetworkAction.IMPROVE),
    ]
    q1_selected = solve_c2.result.selected_actions[1]
    assert "defer_candidate_site" not in q1_selected.notes
    assert q1_selected.lease_admissibility is not None
    assert q1_selected.lease_admissibility.entity_id == site_id
    assert (
        q1_selected.lease_admissibility.evidence_snapshot_id
        == valid_store_lease.source_snapshot_id
    )
    for alt in solve_c2.result.alternatives:
        assert all("defer_candidate_site" not in a.notes for a in alt.actions)

    # Case D: Defer-then-OPEN is preserved when candidate is admissible in both
    # Q4 and Q1, while Q4 OPEN -> Q1 defer is blocked despite higher Q4 GM.
    both_periods_admissible = replace(pilot_terms, signing_deadline=date(2027, 2, 15))
    constraints_d = NetPlanConstraints(
        max_budget=10.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    cand_q4_higher = [
        {
            "candidate_site_id": site_id,
            "period_key": "2026Q4",
            "expected_gross_margin": 200_000.0,
            "open_cost": 5.0,
            "risk_score": 0.1,
            "source_snapshot_ids": ["sim-2026Q4"],
        },
        {
            "candidate_site_id": site_id,
            "period_key": "2027Q1",
            "expected_gross_margin": 100_000.0,
            "open_cost": 5.0,
            "risk_score": 0.1,
            "source_snapshot_ids": ["sim-2027Q1"],
        },
    ]
    _scn_d, solve_d, mip_d = _run_service(
        existing_stores=[],
        candidate_sites=cand_q4_higher,
        constraints=constraints_d,
        store_leases={},
        candidate_leases={site_id: both_periods_admissible},
    )
    assert solve_d.result.solver_status == "optimal"
    assert [(a.period_key, a.action) for a in solve_d.result.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.OPEN),
    ]
    assert "defer_candidate_site" in solve_d.result.selected_actions[0].notes
    assert len(solve_d.result.alternatives) == 1
    assert [
        (a.period_key, a.action, "defer_candidate_site" in a.notes)
        for a in solve_d.result.alternatives[0].actions
    ] == [
        ("2026Q4", NetworkAction.KEEP, True),
        ("2027Q1", NetworkAction.KEEP, True),
    ]
    assert solve_d.result.selected_actions == mip_d.selected_actions
    assert solve_d.result.alternatives == mip_d.alternatives

    # Case E: Independent validator rejects a forged Q4 OPEN -> Q1 defer result.
    forged_q4_open = next(
        o
        for o in _scn_d.options_by_entity[site_id]
        if o.period_key == "2026Q4" and o.action is NetworkAction.OPEN
    )
    forged_q1_defer = next(
        o
        for o in _scn_d.options_by_entity[site_id]
        if o.period_key == "2027Q1" and "defer_candidate_site" in o.notes
    )
    forged_candidate = optimizer._candidate_from_selected(
        (forged_q4_open, forged_q1_defer),
        constraints_d,
        100_000.0,
        options_by_entity=_scn_d.options_by_entity,
    )
    forged_result = replace(
        solve_d.result,
        objective_value=forged_candidate.objective_value,
        selected_actions=forged_candidate.actions,
        expected_gross_margin=forged_candidate.expected_gross_margin,
        budget_usage=forged_candidate.budget_usage,
        average_risk=forged_candidate.average_risk,
        capacity_delta=forged_candidate.capacity_delta,
        action_counts=forged_candidate.action_counts,
        binding_constraints=forged_candidate.binding_constraints,
        alternatives=(),
    )
    forged_violations = validate_network_plan_solve_result(
        options_by_entity=_scn_d.options_by_entity,
        constraints=constraints_d,
        solve_result=forged_result,
        alternative_limit=None,
        expected_solver_version=forged_result.solver_version,
    )
    assert "selected_actions_continuity_violation" in forged_violations

    # Case F: 3-period mixed lifecycle (Q4 candidate -> Q1 candidate -> Q2 existing).
    # Q4 OPEN -> Q1 defer -> Q2 KEEP must not bypass Q1 admissibility or be chosen.
    store_q2 = [
        {
            "store_id": site_id,
            "period_key": "2027Q2",
            "baseline_gross_margin": 100_000.0,
            "improve_cost": 5.0,
            "move_cost": 5.0,
            "keep_risk": 0.1,
            "improve_risk": 0.2,
            "move_risk": 0.2,
            "exit_risk": 0.2,
            "source_snapshot_ids": ["sim-2027Q2"],
        }
    ]
    constraints_f = NetPlanConstraints(
        max_budget=10.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.OPEN: 1},
    )
    scn_f_blocked, solve_f_blocked, mip_f_blocked = _run_service(
        existing_stores=store_q2,
        candidate_sites=cand_q4_higher,
        constraints=constraints_f,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
        planning_horizon="2026-10-01..2027-06-30",
    )
    assert solve_f_blocked.result.infeasible is True
    assert mip_f_blocked.infeasible is True
    # Confirm apply_lease_admissibility_to_options does not propagate Q4 OPEN across Q1 defer into Q2.
    q4_open_opt = next(
        o
        for o in scn_f_blocked.options_by_entity[site_id]
        if o.period_key == "2026Q4" and o.action is NetworkAction.OPEN
    )
    q1_defer_opt = next(
        o
        for o in scn_f_blocked.options_by_entity[site_id]
        if o.period_key == "2027Q1" and "defer_candidate_site" in o.notes
    )
    q2_keep_opt = next(
        o
        for o in scn_f_blocked.options_by_entity[site_id]
        if o.period_key == "2027Q2" and o.action is NetworkAction.KEEP
    )
    propagated_check = apply_lease_admissibility_to_options(
        {site_id: (q4_open_opt, q1_defer_opt, q2_keep_opt)},
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
        planning_horizon="2026-10-01..2027-06-30",
    )
    q2_keep_blocked = propagated_check[site_id][2]
    assert q2_keep_blocked.lease_admissibility is not None
    assert q2_keep_blocked.lease_admissibility.status is LeaseAdmissibilityStatus.UNMEASURED

    _scn_f_ok, solve_f_ok, mip_f_ok = _run_service(
        existing_stores=store_q2,
        candidate_sites=cand_q4_higher,
        constraints=constraints_f,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: both_periods_admissible},
        planning_horizon="2026-10-01..2027-06-30",
    )
    assert solve_f_ok.result.solver_status == "optimal"
    assert solve_f_ok.result.selected_actions == mip_f_ok.selected_actions
    assert [(a.period_key, a.action) for a in solve_f_ok.result.selected_actions] == [
        ("2026Q4", NetworkAction.KEEP),
        ("2027Q1", NetworkAction.OPEN),
        ("2027Q2", NetworkAction.KEEP),
    ]
    assert "defer_candidate_site" in solve_f_ok.result.selected_actions[0].notes
    assert "defer_candidate_site" not in solve_f_ok.result.selected_actions[2].notes


def test_relocation_blocks_double_occupancy_of_destination_store_and_preserves_single_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    store_a = "STR-KHH-002"
    site_b = "CND-TXG-CENTRAL-02"
    lease_a = dataset.stores_by_id[store_a]
    cand_b = dataset.candidates_by_id[site_b]
    lease_b = replace(
        lease_a,
        store_id=site_b,
        lease_contract_id="SIM-B",
        lease_start_date=date(2026, 11, 1),
        lease_expiry_date=date(2029, 10, 31),
        source_snapshot_id="sim-B",
        restoration_cost_estimate=5.0,
    )
    existing_three = [
        {
            "store_id": store_a,
            "period_key": "2026Q4",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "move_destination_site_id": site_b,
            "source_snapshot_ids": ["sim-a-q4"],
        },
        {
            "store_id": store_a,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "source_snapshot_ids": ["sim-a-q1"],
        },
        {
            "store_id": site_b,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "source_snapshot_ids": ["sim-b-q1"],
        },
    ]

    def _run_reloc(
        existing_rows: list[dict[str, object]],
        constraints: NetPlanConstraints,
    ):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scenario = service.create_scenario(
            tenant_id="tenant-reloc-occupancy",
            scenario_name="reloc-occupancy-check",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=existing_rows,
            store_leases={store_a: lease_a, site_b: lease_b},
            candidate_leases={site_b: cand_b},
            correlation_id="corr-reloc-occ",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scenario, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        mip_res = planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )
        return scenario, solve, mip_res

    # Case 1a: MOVE(A->B in Q4) + KEEP(A at B in Q1) + KEEP(B at B in Q1) must be blocked.
    c_move_keep = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.KEEP: 2},
    )
    _scn_1a, solve_1a, mip_1a = _run_reloc(existing_three, c_move_keep)
    assert solve_1a.result.infeasible is True
    assert mip_1a.infeasible is True
    diag_1a = [
        d for d in solve_1a.result.diagnostics if d.violated_constraint == "destination_site_exclusivity"
    ]
    assert diag_1a
    assert set(diag_1a[0].affected_stores) == {store_a, site_b}

    # Case 1b: MOVE(A->B in Q4) + EXIT(A at B in Q1) + EXIT(B at B in Q1) must be blocked too.
    c_move_exit = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.EXIT: 2},
    )
    _scn_1b, solve_1b, mip_1b = _run_reloc(existing_three, c_move_exit)
    assert solve_1b.result.infeasible is True
    assert mip_1b.infeasible is True
    diag_1b = [
        d for d in solve_1b.result.diagnostics if d.violated_constraint == "destination_site_exclusivity"
    ]
    assert diag_1b
    assert set(diag_1b[0].affected_stores) == {store_a, site_b}

    # Case 1c: Without min_action_counts, primary and all alternatives avoid moving A onto occupied B.
    c_free = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    scn_1c, solve_1c, mip_1c = _run_reloc(existing_three, c_free)
    assert solve_1c.result.solver_status == "optimal"
    assert mip_1c.solver_status == "optimal"
    all_plans = [solve_1c.result.selected_actions, *(alt.actions for alt in solve_1c.result.alternatives)]
    for plan in all_plans:
        assert not any(
            opt.entity_id == store_a and opt.action is NetworkAction.MOVE
            for opt in plan
        )

    # Case 1d: Independent validator rejects forged double-occupancy in primary and alternative.
    forged_a_move = next(
        o
        for o in scn_1c.options_by_entity[store_a]
        if o.period_key == "2026Q4" and o.action is NetworkAction.MOVE
    )
    forged_a_keep_b = next(
        o
        for o in scn_1c.options_by_entity[store_a]
        if o.period_key == "2027Q1"
        and o.action is NetworkAction.KEEP
        and o.lease_admissibility is not None
        and o.lease_admissibility.entity_id == site_b
    )
    forged_b_keep = next(
        o
        for o in scn_1c.options_by_entity[site_b]
        if o.period_key == "2027Q1" and o.action is NetworkAction.KEEP
    )
    forged_cand = optimizer._candidate_from_selected(
        (forged_a_move, forged_a_keep_b, forged_b_keep),
        c_free,
        100_000.0,
        options_by_entity=scn_1c.options_by_entity,
    )
    forged_primary_res = replace(
        solve_1c.result,
        objective_value=forged_cand.objective_value,
        selected_actions=forged_cand.actions,
        expected_gross_margin=forged_cand.expected_gross_margin,
        budget_usage=forged_cand.budget_usage,
        average_risk=forged_cand.average_risk,
        capacity_delta=forged_cand.capacity_delta,
        action_counts=forged_cand.action_counts,
        binding_constraints=forged_cand.binding_constraints,
        alternatives=(),
    )
    forged_primary_v = validate_network_plan_solve_result(
        options_by_entity=scn_1c.options_by_entity,
        constraints=c_free,
        solve_result=forged_primary_res,
        alternative_limit=None,
        expected_solver_version=forged_primary_res.solver_version,
    )
    assert "selected_actions_infeasible" in forged_primary_v

    forged_alt_res = replace(
        solve_1c.result,
        alternatives=(forged_cand,),
    )
    forged_alt_v = validate_network_plan_solve_result(
        options_by_entity=scn_1c.options_by_entity,
        constraints=c_free,
        solve_result=forged_alt_res,
        alternative_limit=None,
        expected_solver_version=forged_alt_res.solver_version,
    )
    assert "alternative_infeasible" in forged_alt_v

    # Case 1e: Single legal relocation without colliding store B entity succeeds.
    c_single_move = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.KEEP: 1},
    )
    _scn_1e, solve_1e, mip_1e = _run_reloc(existing_three[:2], c_single_move)
    assert solve_1e.result.solver_status == "optimal"
    assert mip_1e.solver_status == "optimal"
    assert [(a.entity_id, a.period_key, a.action) for a in solve_1e.result.selected_actions] == [
        (store_a, "2026Q4", NetworkAction.MOVE),
        (store_a, "2027Q1", NetworkAction.KEEP),
    ]
    assert "sim-B" in solve_1e.result.selected_actions[1].source_snapshot_ids


def test_whitespace_entity_id_unified_and_cannot_bypass_candidate_open_before_operate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    site_id = "CND-TXG-CENTRAL-02"
    pilot_terms = dataset.candidates_by_id[site_id]
    valid_store_lease = replace(
        dataset.stores_by_id["STR-KHH-002"],
        store_id=site_id,
        lease_expiry_date=date(2028, 12, 31),
        alteration_permitted=True,
        landlord_consent_status=LandlordConsentStatus.APPROVED,
    )
    constraints = NetPlanConstraints(
        max_budget=1.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    cand_padded = [
        {
            "candidate_site_id": f" {site_id}",
            "period_key": "2026Q4",
            "expected_gross_margin": 100_000.0,
            "open_cost": 10.0,
            "risk_score": 0.8,
            "source_snapshot_ids": ["sim-cand-q4"],
        }
    ]
    cand_clean = [{**cand_padded[0], "candidate_site_id": site_id}]
    store_q1 = [
        {
            "store_id": site_id,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "source_snapshot_ids": ["sim-store-q1"],
        }
    ]

    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    scn_clean = service.create_scenario(
        tenant_id="tenant-ws-id",
        scenario_name="clean-id",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=store_q1,
        candidate_sites=cand_clean,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
        correlation_id="corr-ws-clean",
    )
    scn_padded = service.create_scenario(
        tenant_id="tenant-ws-id",
        scenario_name="padded-id",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=store_q1,
        candidate_sites=cand_padded,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
        correlation_id="corr-ws-padded",
    )
    assert list(scn_padded.options_by_entity) == [site_id]
    assert scn_padded.options_by_entity == scn_clean.options_by_entity
    solve_padded = service.solve(scn_padded.scenario_id, alternative_limit=2)
    exec_padded = production.NetPlanProductionExecutor().execute(
        scn_padded, alternative_limit=2
    ).result
    assert solve_padded.result.to_dict() == exec_padded.to_dict()
    assert solve_padded.result.infeasible is True
    assert (
        validate_network_plan_solve_result(
            options_by_entity=scn_padded.options_by_entity,
            constraints=constraints,
            solve_result=solve_padded.result,
            alternative_limit=None,
            expected_solver_version=solve_padded.result.solver_version,
        )
        == ()
    )

    # Partial update: Q1 existing store first, then update candidate_sites with leading whitespace.
    scn_partial = service.create_scenario(
        tenant_id="tenant-ws-id",
        scenario_name="partial-update-id",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=store_q1,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
        correlation_id="corr-ws-partial",
    )
    updated_partial = service.update_scenario(
        scn_partial.scenario_id,
        candidate_sites=cand_padded,
        store_leases={site_id: valid_store_lease},
        candidate_leases={site_id: pilot_terms},
    )
    assert list(updated_partial.options_by_entity) == [site_id]
    solve_partial = service.solve(scn_partial.scenario_id, alternative_limit=2)
    assert solve_partial.result.infeasible is True
    assert (
        validate_network_plan_solve_result(
            options_by_entity=updated_partial.options_by_entity,
            constraints=constraints,
            solve_result=solve_partial.result,
            alternative_limit=None,
            expected_solver_version=solve_partial.result.solver_version,
        )
        == ()
    )

    # Ambiguous overlapping period after whitespace normalization must be rejected.
    with pytest.raises(ValueError, match="candidate_sites and existing_stores in period"):
        service.update_scenario(
            scn_partial.scenario_id,
            existing_stores=[
                *store_q1,
                {
                    "store_id": f" {site_id} ",
                    "period_key": "2026Q4",
                    "baseline_gross_margin": 100_000.0,
                    "source_snapshot_ids": ["sim-store-q4"],
                },
            ],
            store_leases={site_id: valid_store_lease},
            candidate_leases={site_id: pilot_terms},
        )

    # Raw ActionOption / options_by_entity with whitespace entity_id is rejected fail-closed.
    padded_raw = {
        f" {site_id}": (
            ActionOption(
                entity_id=f" {site_id}",
                action=NetworkAction.OPEN,
                expected_gross_margin=100_000.0,
                budget_cost=10.0,
                risk_score=0.8,
                period_key="2026Q4",
                source_snapshot_ids=("sim-raw",),
            ),
        )
    }
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        apply_lease_admissibility_to_options(
            padded_raw,
            candidate_leases={site_id: pilot_terms},
            planning_horizon="2026-10-01..2027-03-31",
        )
    raw_scenario = NetPlanScenario.create(
        tenant_id="tenant-ws-id",
        scenario_name="raw-ws",
        planning_horizon="2026-10-01..2027-03-31",
        options_by_entity=padded_raw,
        constraints=NetPlanConstraints(max_budget=1.0),
        correlation_id="corr-raw-ws",
    )
    with pytest.raises(production.NetPlanProductionInputError, match="leading or trailing whitespace"):
        production.NetPlanProductionExecutor().execute(raw_scenario, alternative_limit=1)


def test_required_action_counts_diagnosed_for_cumulative_and_per_period_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    store_rows = [
        {
            "store_id": "STR-A",
            "period_key": period_key,
            "baseline_gross_margin": 100.0,
            "improve_cost": 1.0,
            "labour_headcount": {"KEEP": 0.0, "IMPROVE": 1.0, "MOVE": 0.0, "EXIT": 0.0},
            "source_snapshot_ids": [f"sim-{period_key}"],
        }
        for period_key in ("2026Q4", "2027Q1")
    ]

    def _run_diag_case(constraints: NetPlanConstraints):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scn = service.create_scenario(
            tenant_id="tenant-req-diag",
            scenario_name="req-action-diag",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=store_rows,
            correlation_id="corr-req-diag",
        )
        solve = service.solve(scn.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scn, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scn.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        return solve.result

    ok_res = _run_diag_case(
        NetPlanConstraints(
            max_budget=100.0,
            max_labour_headcount=2.0,
            min_action_counts={NetworkAction.IMPROVE: 2},
            enforce_multiperiod_sequencing=True,
        )
    )
    assert ok_res.solver_status == "optimal"

    cum_labour_inf = _run_diag_case(
        NetPlanConstraints(
            max_budget=100.0,
            max_labour_headcount=1.0,
            min_action_counts={NetworkAction.IMPROVE: 2},
            enforce_multiperiod_sequencing=True,
        )
    )
    assert cum_labour_inf.infeasible is True
    assert "max_labour_headcount" in {d.violated_constraint for d in cum_labour_inf.diagnostics}
    assert all(d.violated_constraint != "combined_constraints" for d in cum_labour_inf.diagnostics)

    period_labour_inf = _run_diag_case(
        NetPlanConstraints(
            max_budget=100.0,
            max_labour_headcount_by_period={"2027Q1": 0.0},
            min_action_counts={NetworkAction.IMPROVE: 2},
            enforce_multiperiod_sequencing=True,
        )
    )
    assert period_labour_inf.infeasible is True
    assert "max_labour_headcount_by_period.2027Q1" in {
        d.violated_constraint for d in period_labour_inf.diagnostics
    }
    assert all(d.violated_constraint != "combined_constraints" for d in period_labour_inf.diagnostics)

    period_budget_inf = _run_diag_case(
        NetPlanConstraints(
            max_budget=100.0,
            max_budget_by_period={"2027Q1": 0.0},
            min_action_counts={NetworkAction.IMPROVE: 2},
            enforce_multiperiod_sequencing=True,
        )
    )
    assert period_budget_inf.infeasible is True
    assert "max_budget_by_period.2027Q1" in {
        d.violated_constraint for d in period_budget_inf.diagnostics
    }
    assert all(d.violated_constraint != "combined_constraints" for d in period_budget_inf.diagnostics)


def test_single_period_cap_preserves_sequencing_unmodelled_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    store_q4 = [
        {
            "store_id": "STR-A",
            "period_key": "2026Q4",
            "baseline_gross_margin": 100.0,
            "improve_cost": 1.0,
            "source_snapshot_ids": ["sim-2026Q4"],
        }
    ]
    c_base = NetPlanConstraints(max_budget=100.0)
    c_single_cap = NetPlanConstraints(
        max_budget=100.0,
        max_budget_by_period={"2026Q4": 100.0},
    )
    assert ConstraintClass.SEQUENCING in c_single_cap.unmodelled_classes()
    assert ConstraintClass.SEQUENCING not in c_single_cap.modelled_classes()

    policy_repo = InMemoryDecisionPolicyRepository(
        [
            replace(
                default_netplan_disclosure_policy("tenant-single-seq"),
                effective_from=datetime(2020, 1, 1, tzinfo=UTC),
            )
        ]
    )

    def _run_single(constraints: NetPlanConstraints):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(
            repository=repo,
            policy_repository=policy_repo,
        )
        scn = service.create_scenario(
            tenant_id="tenant-single-seq",
            scenario_name="single-period-sequencing",
            planning_horizon="2026Q4",
            constraints=constraints,
            existing_stores=store_q4,
            correlation_id="corr-single-seq",
        )
        solve = service.solve(scn.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scn, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scn.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        return service, scn, solve

    _svc_base, _scn_base, solve_base = _run_single(c_base)
    svc_cap, scn_cap, solve_cap = _run_single(c_single_cap)

    assert solve_cap.result.solver_status == "optimal"
    assert solve_cap.result.selected_actions == solve_base.result.selected_actions
    assert [alt.actions for alt in solve_cap.result.alternatives] == [
        alt.actions for alt in solve_base.result.alternatives
    ]
    assert ConstraintClass.SEQUENCING in solve_cap.result.unmodelled_constraint_classes
    assert ConstraintClass.SEQUENCING not in solve_cap.result.modelled_constraint_classes
    inspection = svc_cap.inspect_approval_disclosure(scn_cap.scenario_id)
    assert inspection["blocker"] == "disclosure_policy_or_acknowledgement"

    # Contrast: two distinct periods with per-period caps model SEQUENCING.
    c_two_periods = NetPlanConstraints(
        max_budget=100.0,
        max_budget_by_period={"2026Q4": 100.0, "2027Q1": 100.0},
    )
    assert ConstraintClass.SEQUENCING in c_two_periods.modelled_classes()
    assert ConstraintClass.SEQUENCING not in c_two_periods.unmodelled_classes()


def test_terminated_store_lease_cannot_be_reused_across_entities_or_periods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    dataset = load_lease_dataset(
        Path(__file__).resolve().parents[3]
        / "docs/evidence/human-decisions/"
        / "ODP-NET002-LEASE-IMPLEMENTATION-001/pilot_simulated_leases.json"
    )
    store_a = "STR-KHH-002"
    site_b = "CND-TXG-CENTRAL-02"
    lease_a = dataset.stores_by_id[store_a]
    cand_b = dataset.candidates_by_id[site_b]
    lease_b = replace(
        lease_a,
        store_id=site_b,
        lease_contract_id="SIM-B",
        lease_start_date=date(2026, 11, 1),
        lease_expiry_date=date(2029, 10, 31),
        source_snapshot_id="sim-B",
        restoration_cost_estimate=5.0,
    )
    existing_rows = [
        {
            "store_id": store_a,
            "period_key": "2026Q4",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "move_destination_site_id": site_b,
            "source_snapshot_ids": ["sim-a-q4"],
        },
        {
            "store_id": store_a,
            "period_key": "2027Q1",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "source_snapshot_ids": ["sim-a-q1"],
        },
        {
            "store_id": site_b,
            "period_key": "2027Q2",
            "baseline_gross_margin": 100_000.0,
            "keep_risk": 0.0,
            "move_risk": 0.0,
            "source_snapshot_ids": ["sim-b-q2"],
        },
    ]

    def _run_case(rows: list[dict[str, object]], horizon: str, constraints: NetPlanConstraints):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scenario = service.create_scenario(
            tenant_id="tenant-lease-term-reuse",
            scenario_name="lease-term-reuse-check",
            planning_horizon=horizon,
            constraints=constraints,
            existing_stores=rows,
            store_leases={store_a: lease_a, site_b: lease_b},
            candidate_leases={site_b: cand_b},
            correlation_id="corr-lease-term-reuse",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scenario, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        mip_res = planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )
        return scenario, solve, mip_res

    horizon_3q = "2026-10-01..2027-06-30"

    # Case 1a: MOVE(A->B Q4) + EXIT(A at B Q1) + EXIT(B at B Q2) reuses terminated SIM-B.
    c_double_exit = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.EXIT: 2},
    )
    _scn_de, solve_de, mip_de = _run_case(existing_rows, horizon_3q, c_double_exit)
    assert solve_de.result.infeasible is True
    assert mip_de.infeasible is True
    diag_de = [
        d for d in solve_de.result.diagnostics if d.violated_constraint == "DIAG_LEASE_TERMINATED_REUSE"
    ]
    assert diag_de
    assert set(diag_de[0].affected_stores) == {store_a, site_b}
    assert all(d.violated_constraint != "combined_constraints" for d in solve_de.result.diagnostics)

    # Case 1b: MOVE(A->B Q4) + EXIT(A at B Q1) + KEEP(B at B Q2) also reuses terminated SIM-B.
    c_exit_keep = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.EXIT: 1, NetworkAction.KEEP: 1},
    )
    _scn_ek, solve_ek, mip_ek = _run_case(existing_rows, horizon_3q, c_exit_keep)
    assert solve_ek.result.infeasible is True
    assert mip_ek.infeasible is True
    diag_ek = [
        d for d in solve_ek.result.diagnostics if d.violated_constraint == "DIAG_LEASE_TERMINATED_REUSE"
    ]
    assert diag_ek
    assert set(diag_ek[0].affected_stores) == {store_a, site_b}
    assert all(d.violated_constraint != "combined_constraints" for d in solve_ek.result.diagnostics)

    # Case 1c: Free constraints remain optimal and never reuse terminated SIM-B in primary or alternatives.
    c_free = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
    )
    scn_free, solve_free, mip_free = _run_case(existing_rows, horizon_3q, c_free)
    assert solve_free.result.solver_status == "optimal"
    assert mip_free.solver_status == "optimal"
    for plan in [solve_free.result.selected_actions, *(alt.actions for alt in solve_free.result.alternatives)]:
        assert not optimizer._has_terminated_store_lease_reuse(
            plan, scn_free.options_by_entity, constraints=c_free
        )
        assert not any(
            opt.entity_id == store_a and opt.action is NetworkAction.MOVE
            for opt in plan
        )

    # Case 1d: Independent validator rejects forged primary and alternative reusing terminated SIM-B.
    move_a_q4 = next(
        o
        for o in scn_free.options_by_entity[store_a]
        if o.period_key == "2026Q4" and o.action is NetworkAction.MOVE
    )
    exit_a_at_b_q1 = next(
        o
        for o in scn_free.options_by_entity[store_a]
        if o.period_key == "2027Q1"
        and o.action is NetworkAction.EXIT
        and o.lease_admissibility is not None
        and o.lease_admissibility.entity_id == site_b
    )
    for b_action in (NetworkAction.EXIT, NetworkAction.KEEP):
        b_q2 = next(
            o
            for o in scn_free.options_by_entity[site_b]
            if o.period_key == "2027Q2" and o.action is b_action
        )
        forged_cand = optimizer._candidate_from_selected(
            (move_a_q4, exit_a_at_b_q1, b_q2),
            c_free,
            100_000.0,
            options_by_entity=scn_free.options_by_entity,
        )
        forged_primary = replace(
            solve_free.result,
            objective_value=forged_cand.objective_value,
            selected_actions=forged_cand.actions,
            expected_gross_margin=forged_cand.expected_gross_margin,
            budget_usage=forged_cand.budget_usage,
            average_risk=forged_cand.average_risk,
            capacity_delta=forged_cand.capacity_delta,
            action_counts=forged_cand.action_counts,
            binding_constraints=forged_cand.binding_constraints,
            alternatives=(),
        )
        assert "selected_actions_infeasible" in validate_network_plan_solve_result(
            options_by_entity=scn_free.options_by_entity,
            constraints=c_free,
            solve_result=forged_primary,
            alternative_limit=None,
            expected_solver_version=forged_primary.solver_version,
        )
        forged_alt = replace(solve_free.result, alternatives=(forged_cand,))
        assert "alternative_infeasible" in validate_network_plan_solve_result(
            options_by_entity=scn_free.options_by_entity,
            constraints=c_free,
            solve_result=forged_alt,
            alternative_limit=None,
            expected_solver_version=forged_alt.solver_version,
        )

    # Case 1e: Single legal relocation without colliding entity B remains optimal.
    c_legal = NetPlanConstraints(
        max_budget=1_000_000.0,
        enforce_lease_admissibility=True,
        enforce_multiperiod_sequencing=True,
        min_action_counts={NetworkAction.MOVE: 1, NetworkAction.EXIT: 1},
    )
    _scn_legal, solve_legal, mip_legal = _run_case(
        existing_rows[:2], "2026-10-01..2027-03-31", c_legal
    )
    assert solve_legal.result.solver_status == "optimal"
    assert mip_legal.solver_status == "optimal"
    assert [(a.entity_id, a.period_key, a.action) for a in solve_legal.result.selected_actions] == [
        (store_a, "2026Q4", NetworkAction.MOVE),
        (store_a, "2027Q1", NetworkAction.EXIT),
    ]


@pytest.mark.parametrize(
    ("constraint_kwargs", "use_candidate", "expected_msg"),
    [
        ({"max_labour_headcount": 1.0}, False, "max_labour_headcount"),
        ({"max_construction_days": 1.0}, False, "max_construction_days"),
        ({"max_equipment_units": 1.0}, False, "max_equipment_units"),
        ({"min_coverage_delta": 0.0}, False, "min_coverage_delta"),
        ({"max_open_per_dilution_zone": 1}, True, "max_open_per_dilution_zone"),
    ],
)
def test_lease_blocked_scenario_still_rejects_undeclared_global_inputs_before_infeasible(
    monkeypatch: pytest.MonkeyPatch,
    constraint_kwargs: dict[str, object],
    use_candidate: bool,
    expected_msg: str,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    constraints = NetPlanConstraints(
        max_budget=100.0,
        enforce_lease_admissibility=True,
        **constraint_kwargs,
    )
    scenario = service.create_scenario(
        tenant_id="tenant-undeclared-lease-blocked",
        scenario_name="undeclared-lease-blocked",
        planning_horizon="2026Q4",
        constraints=constraints,
        existing_stores=[
            {
                "store_id": "A",
                "period_key": "2026Q4",
                "baseline_gross_margin": 100.0,
                "source_snapshot_ids": ["sim"],
            }
        ],
        candidate_sites=(
            [
                {
                    "candidate_site_id": "C-1",
                    "period_key": "2026Q4",
                    "expected_gross_margin": 50.0,
                    "open_cost": 10.0,
                    "source_snapshot_ids": ["sim-c"],
                }
            ]
            if use_candidate
            else ()
        ),
        store_leases={},
        candidate_leases={},
        correlation_id="corr-undeclared-lease-blocked",
    )
    with pytest.raises(production.NetPlanProductionInputError, match=expected_msg):
        service.solve(scenario.scenario_id, alternative_limit=2)
    assert repo.get_solve(scenario.scenario_id) is None
    saved = repo.get_scenario(scenario.scenario_id)
    assert saved is not None
    assert saved.status is NetPlanScenarioStatus.DRAFT

    with pytest.raises(ValueError, match=expected_msg):
        planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )


def test_joint_multiperiod_period_caps_diagnose_resource_periods_and_required_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    store_rows = [
        {
            "store_id": "STR-A",
            "period_key": period_key,
            "baseline_gross_margin": 100.0,
            "improve_cost": 1.0,
            "labour_headcount": {"KEEP": 0.0, "IMPROVE": 1.0, "MOVE": 0.0, "EXIT": 0.0},
            "source_snapshot_ids": [f"sim-{period_key}"],
        }
        for period_key in ("2026Q4", "2027Q1")
    ]

    def _run_joint(constraints: NetPlanConstraints):
        repo = InMemoryNetPlanRepository()
        service = NetPlanService(repository=repo)
        scn = service.create_scenario(
            tenant_id="tenant-joint-cap-diag",
            scenario_name="joint-cap-diag",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=store_rows,
            correlation_id="corr-joint-cap-diag",
        )
        solve = service.solve(scn.scenario_id, alternative_limit=2)
        exec_res = production.NetPlanProductionExecutor().execute(
            scn, alternative_limit=2
        ).result
        assert solve.result.to_dict() == exec_res.to_dict()
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scn.options_by_entity,
                constraints=constraints,
                solve_result=solve.result,
                alternative_limit=None,
                expected_solver_version=solve.result.solver_version,
            )
            == ()
        )
        mip_res = planning.solve_network_plan(
            options_by_entity=scn.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )
        return solve.result, mip_res

    for caps in (
        {"2026Q4": 0.0, "2027Q1": 0.0},
        {"2026Q4": 0.5, "2027Q1": 0.5},
    ):
        cp_inf, mip_inf = _run_joint(
            NetPlanConstraints(
                max_budget=100.0,
                min_action_counts={NetworkAction.IMPROVE: 1},
                max_labour_headcount_by_period=caps,
                enforce_multiperiod_sequencing=True,
            )
        )
        assert cp_inf.infeasible is True
        assert mip_inf.infeasible is True
        assert all(d.violated_constraint != "combined_constraints" for d in cp_inf.diagnostics)
        labour_diags = [
            d
            for d in cp_inf.diagnostics
            if d.violated_constraint == "max_labour_headcount_by_period"
        ]
        assert labour_diags
        joined = " | ".join(
            [
                labour_diags[0].required_relaxation,
                labour_diags[0].business_impact,
                labour_diags[0].suggested_action,
            ]
        )
        assert "2026Q4" in joined
        assert "2027Q1" in joined
        assert "IMPROVE" in joined

    for raised_period in ("2026Q4", "2027Q1"):
        caps = {"2026Q4": 0.0, "2027Q1": 0.0}
        caps[raised_period] = 1.0
        cp_ok, mip_ok = _run_joint(
            NetPlanConstraints(
                max_budget=100.0,
                min_action_counts={NetworkAction.IMPROVE: 1},
                max_labour_headcount_by_period=caps,
                enforce_multiperiod_sequencing=True,
            )
        )
        assert cp_ok.solver_status == "optimal"
        assert mip_ok.solver_status == "optimal"
        improve_periods = [
            a.period_key for a in cp_ok.selected_actions if a.action is NetworkAction.IMPROVE
        ]
        assert improve_periods == [raised_period]

    budget_inf, _mip_b = _run_joint(
        NetPlanConstraints(
            max_budget=100.0,
            min_action_counts={NetworkAction.IMPROVE: 1},
            max_budget_by_period={"2026Q4": 0.0, "2027Q1": 0.0},
            enforce_multiperiod_sequencing=True,
        )
    )
    assert budget_inf.infeasible is True
    assert "max_budget_by_period" in {d.violated_constraint for d in budget_inf.diagnostics}
    assert all(d.violated_constraint != "combined_constraints" for d in budget_inf.diagnostics)


def test_cross_resource_period_caps_preserve_joint_trajectory_conflict(monkeypatch) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    rows = [
        {
            "store_id": "STR-A", "period_key": pk,
            "baseline_gross_margin": 100.0, "keep_risk": 0.0, "improve_risk": 0.0,
            "improve_cost": 1.0,
            "labour_headcount": {"KEEP": 0, "IMPROVE": 1, "MOVE": 0, "EXIT": 0},
            "source_snapshot_ids": [f"sim-{pk}"],
        }
        for pk in ("2026Q4", "2027Q1")
    ]
    for raised in (None, "labour", "budget"):
        constraints = NetPlanConstraints(
            max_budget=100, enforce_multiperiod_sequencing=True,
            min_action_counts={NetworkAction.IMPROVE: 1},
            max_labour_headcount_by_period={"2026Q4": int(raised == "labour"), "2027Q1": 1},
            max_budget_by_period={"2026Q4": 1, "2027Q1": int(raised == "budget")},
        )
        scenario = service.create_scenario(
            tenant_id="sim-joint", scenario_name="cross-resource",
            planning_horizon="2026-10-01..2027-03-31", constraints=constraints,
            existing_stores=rows, correlation_id="sim-joint",
        )
        cp = service.solve(scenario.scenario_id, alternative_limit=2).result
        mip = planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity, constraints=constraints, alternative_limit=2,
        )
        for result in (cp, mip):
            assert validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity, constraints=constraints,
                solve_result=result, alternative_limit=None, expected_solver_version=result.solver_version,
            ) == ()
            if raised is None:
                assert result.infeasible
                text = " | ".join(str(d) for d in result.diagnostics)
                for required in ("max_labour_headcount_by_period.2026Q4", "max_budget_by_period.2027Q1", "min_action_counts.IMPROVE=1"):
                    assert required in text
                assert "combined_constraints" not in text
            else:
                assert result.solver_status == "optimal"
                assert [(a.period_key, a.action) for a in result.selected_actions] == [
                    ("2026Q4", NetworkAction.IMPROVE if raised == "labour" else NetworkAction.KEEP),
                    ("2027Q1", NetworkAction.KEEP if raised == "labour" else NetworkAction.IMPROVE),
                ]


def test_cross_resource_period_caps_without_action_counts_diagnose_exit_continuity_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    rows = [
        {
            "store_id": "STR-A",
            "period_key": pk,
            "baseline_gross_margin": 100.0,
            "keep_risk": 0.0,
            "exit_cost": exit_cost,
            "labour_headcount": {
                "KEEP": labour,
                "IMPROVE": labour,
                "MOVE": labour,
                "EXIT": labour,
            },
            "source_snapshot_ids": [f"sim-{pk}"],
        }
        for pk, exit_cost, labour in (("2026Q4", 1.0, 0), ("2027Q1", 0.0, 1))
    ]
    for raised in (None, "q4_budget", "q1_labour"):
        constraints = NetPlanConstraints(
            max_budget=100.0,
            enforce_multiperiod_sequencing=True,
            max_budget_by_period={"2026Q4": 1.0 if raised == "q4_budget" else 0.0},
            max_labour_headcount_by_period={"2027Q1": 1.0 if raised == "q1_labour" else 0.0},
        )
        assert constraints.min_action_counts == {}
        assert constraints.max_action_counts == {}
        scenario = service.create_scenario(
            tenant_id="sim-joint-no-counts",
            scenario_name=f"joint-no-counts-{raised}",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=rows,
            correlation_id=f"sim-joint-no-counts-{raised}",
        )
        cp = service.solve(scenario.scenario_id, alternative_limit=2).result
        mip = planning.solve_network_plan(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            alternative_limit=2,
        )
        for result in (cp, mip):
            assert (
                validate_network_plan_solve_result(
                    options_by_entity=scenario.options_by_entity,
                    constraints=constraints,
                    solve_result=result,
                    alternative_limit=None,
                    expected_solver_version=result.solver_version,
                )
                == ()
            )
            if raised is None:
                assert result.infeasible is True
                text = " | ".join(str(d) for d in result.diagnostics)
                assert "max_budget_by_period.2026Q4" in text
                assert "max_labour_headcount_by_period.2027Q1" in text
                assert "exit" in text.lower()
                assert "combined_constraints" not in text
                assert "min_action_counts" not in text
                assert "action requirements ()" not in text
            elif raised == "q4_budget":
                assert result.solver_status == "optimal"
                assert [(a.period_key, a.action) for a in result.selected_actions] == [
                    ("2026Q4", NetworkAction.EXIT),
                ]
            else:
                assert result.solver_status == "optimal"
                assert [(a.period_key, a.action) for a in result.selected_actions] == [
                    ("2026Q4", NetworkAction.KEEP),
                    ("2027Q1", NetworkAction.KEEP),
                ]


def _five_store_two_period_rows() -> list[dict[str, object]]:
    return [
        {
            "store_id": f"STR-{idx}",
            "period_key": pk,
            "baseline_gross_margin": 100.0,
            "keep_risk": 0.0,
            "exit_cost": exit_cost,
            "labour_headcount": {
                "KEEP": labour,
                "IMPROVE": labour,
                "MOVE": labour,
                "EXIT": labour,
            },
            "source_snapshot_ids": [f"sim-{idx}-{pk}"],
        }
        for idx in range(5)
        for pk, exit_cost, labour in (("2026Q4", 1.0, 0), ("2027Q1", 0.0, 1))
    ]


def test_five_store_cross_resource_period_caps_without_action_counts_diagnose_exit_continuity_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    rows = _five_store_two_period_rows()
    for q4_budget, q1_labour in ((0.0, 0.0), (5.0, 0.0), (0.0, 5.0)):
        constraints = NetPlanConstraints(
            max_budget=100.0,
            enforce_multiperiod_sequencing=True,
            max_budget_by_period={"2026Q4": q4_budget},
            max_labour_headcount_by_period={"2027Q1": q1_labour},
        )
        assert constraints.min_action_counts == {}
        assert constraints.max_action_counts == {}
        scenario = service.create_scenario(
            tenant_id="sim-five-store-joint",
            scenario_name=f"five-store-{int(q4_budget)}-{int(q1_labour)}",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=constraints,
            existing_stores=rows,
            correlation_id=f"sim-five-store-{int(q4_budget)}-{int(q1_labour)}",
        )
        solve = service.solve(scenario.scenario_id, alternative_limit=2)
        replay = production.NetPlanProductionExecutor().execute(
            scenario, alternative_limit=2
        )
        expected_hash = compute_solver_problem_hash(
            scenario.options_by_entity, constraints, 100_000.0, 2
        )
        assert solve.problem_hash == expected_hash
        assert solve.execution_metadata["problem_hash"] == expected_hash
        cp = solve.result
        assert cp.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=cp,
                alternative_limit=None,
                expected_solver_version=production.NETPLAN_PRODUCTION_SOLVER_VERSION,
            )
            == ()
        )
        assert replay.metadata["problem_hash"] == solve.problem_hash
        assert replay.result.solver_status == cp.solver_status
        assert replay.result.objective_value == cp.objective_value
        assert replay.result.selected_actions == cp.selected_actions
        assert replay.result.diagnostics == cp.diagnostics
        if q4_budget == 0.0 and q1_labour == 0.0:
            assert cp.infeasible is True
            codes = {d.violated_constraint for d in cp.diagnostics}
            assert "joint_resource_caps" in codes
            assert "combined_constraints" not in codes
            assert "diagnostic_search_limit" not in codes
            text = " | ".join(str(d) for d in cp.diagnostics)
            assert "max_budget_by_period.2026Q4" in text
            assert "max_labour_headcount_by_period.2027Q1" in text
            assert "exit" in text.lower()
            assert "combined_constraints" not in text
            assert "min_action_counts" not in text
            assert "action requirements ()" not in text
        elif q4_budget == 5.0:
            assert cp.solver_status == "optimal"
            assert cp.budget_usage == pytest.approx(5.0)
            assert [
                (a.entity_id, a.period_key, a.action)
                for a in sorted(cp.selected_actions, key=lambda item: (item.entity_id, item.period_key))
            ] == [(f"STR-{idx}", "2026Q4", NetworkAction.EXIT) for idx in range(5)]
        else:
            assert cp.solver_status == "optimal"
            assert cp.budget_usage == pytest.approx(0.0)
            assert cp.objective_value == pytest.approx(1000.0)
            assert [
                (a.entity_id, a.period_key, a.action)
                for a in sorted(cp.selected_actions, key=lambda item: (item.entity_id, item.period_key))
            ] == [
                (f"STR-{idx}", pk, NetworkAction.KEEP)
                for idx in range(5)
                for pk in ("2026Q4", "2027Q1")
            ]


def test_five_store_cross_store_joint_cap_exceeding_search_limit_reports_diagnostic_search_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    constraints = NetPlanConstraints(
        max_budget=100.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 2.0},
        max_labour_headcount_by_period={"2027Q1": 2.0},
    )
    assert constraints.min_action_counts == {}
    assert constraints.max_action_counts == {}
    scenario = service.create_scenario(
        tenant_id="sim-five-store-limit",
        scenario_name="five-store-search-limit",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=_five_store_two_period_rows(),
        correlation_id="sim-five-store-limit",
    )
    solve = service.solve(scenario.scenario_id, alternative_limit=2)
    cp = solve.result
    assert cp.solver_version == production.NETPLAN_PRODUCTION_SOLVER_VERSION
    assert cp.infeasible is True
    codes = {d.violated_constraint for d in cp.diagnostics}
    assert "diagnostic_search_limit" in codes
    assert "combined_constraints" not in codes
    assert "joint_resource_caps" not in codes
    assert (
        validate_network_plan_solve_result(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            solve_result=cp,
            alternative_limit=None,
            expected_solver_version=production.NETPLAN_PRODUCTION_SOLVER_VERSION,
        )
        == ()
    )


def test_five_store_single_binding_cap_without_action_counts_does_not_blame_dominated_option_cap() -> None:
    options: dict[str, tuple[ActionOption, ...]] = {
        "STR-0": (
            ActionOption(
                "STR-0",
                NetworkAction.KEEP,
                expected_gross_margin=100.0,
                budget_cost=20.0,
                risk_score=0.0,
                period_key="2026Q4",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2026Q4",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.IMPROVE,
                expected_gross_margin=120.0,
                budget_cost=30.0,
                risk_score=0.0,
                period_key="2026Q4",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2026Q4",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.MOVE,
                expected_gross_margin=110.0,
                budget_cost=30.0,
                risk_score=0.0,
                period_key="2026Q4",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2026Q4",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.EXIT,
                expected_gross_margin=0.0,
                budget_cost=25.0,
                risk_score=0.0,
                period_key="2026Q4",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2026Q4",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.KEEP,
                expected_gross_margin=100.0,
                budget_cost=0.0,
                risk_score=0.0,
                period_key="2027Q1",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2027Q1",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.IMPROVE,
                expected_gross_margin=120.0,
                budget_cost=0.0,
                risk_score=0.0,
                period_key="2027Q1",
                labour_headcount=5,
                source_snapshot_ids=("sim-0-2027Q1",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.MOVE,
                expected_gross_margin=110.0,
                budget_cost=0.0,
                risk_score=0.0,
                period_key="2027Q1",
                labour_headcount=5,
                source_snapshot_ids=("sim-0-2027Q1",),
            ),
            ActionOption(
                "STR-0",
                NetworkAction.EXIT,
                expected_gross_margin=0.0,
                budget_cost=0.0,
                risk_score=0.0,
                period_key="2027Q1",
                labour_headcount=0,
                source_snapshot_ids=("sim-0-2027Q1",),
            ),
        )
    }
    for idx in range(1, 5):
        entity_id = f"STR-{idx}"
        options[entity_id] = tuple(
            ActionOption(
                entity_id,
                action,
                expected_gross_margin=100.0 if action is not NetworkAction.EXIT else 0.0,
                budget_cost=0.0,
                risk_score=0.0,
                period_key=pk,
                labour_headcount=0,
                source_snapshot_ids=(f"sim-{idx}-{pk}",),
            )
            for pk in ("2026Q4", "2027Q1")
            for action in (
                NetworkAction.KEEP,
                NetworkAction.IMPROVE,
                NetworkAction.MOVE,
                NetworkAction.EXIT,
            )
        )
    constraints = NetPlanConstraints(
        max_budget=100.0,
        enforce_multiperiod_sequencing=True,
        max_budget_by_period={"2026Q4": 10.0},
        max_labour_headcount_by_period={"2027Q1": 1.0},
    )
    diagnostics = optimizer.diagnose_infeasible(options, constraints)
    codes = {d.violated_constraint for d in diagnostics}
    assert "max_budget_by_period.2026Q4" in codes
    assert "joint_resource_caps" not in codes
    assert all("max_labour_headcount_by_period.2027Q1" not in str(d) for d in diagnostics)


def test_single_binding_cap_without_action_counts_does_not_blame_dominated_option_cap() -> None:
    options = {
        "STR-A": (
            ActionOption(
                "STR-A",
                NetworkAction.KEEP,
                expected_gross_margin=100.0,
                budget_cost=20.0,
                risk_score=0.0,
                labour_headcount=0,
                source_snapshot_ids=("sim-a",),
            ),
            ActionOption(
                "STR-A",
                NetworkAction.IMPROVE,
                expected_gross_margin=120.0,
                budget_cost=30.0,
                risk_score=0.0,
                labour_headcount=5,
                source_snapshot_ids=("sim-a",),
            ),
        )
    }
    constraints = NetPlanConstraints(max_budget=10.0, max_labour_headcount=1)
    diagnostics = optimizer.diagnose_infeasible(options, constraints)
    codes = {d.violated_constraint for d in diagnostics}
    assert "max_budget" in codes
    assert "joint_resource_caps" not in codes
    assert all("max_labour_headcount" not in str(d) for d in diagnostics)


def _compare_raw_management_actions(scenario, result, actions):
    baseline = ManagementBaselineInput(
        baseline_id=scenario.scenario_id, baseline_name=scenario.scenario_name,
        scenario_id=scenario.scenario_id, actions_by_entity=actions,
        approval_receipt_id="SIM-APR", source_snapshot_ids=tuple(sorted({
            snap for a in result.selected_actions for snap in a.source_snapshot_ids
        })), scope=f"tenant:{scenario.tenant_id}", release_id=scenario.planning_horizon,
    )
    receipt = ManagementApprovalReceipt(
        receipt_id="SIM-APR", source_system="govern", principal_id="exec-1",
        principal_role="executive", decision="APPROVED", approval_reference_id="SIM-GOV",
        issued_at="2026-10-01T00:00:00Z", expires_at="2027-10-01T00:00:00Z",
        scenario_id=scenario.scenario_id, baseline_id=baseline.baseline_id,
        baseline_name=baseline.baseline_name, scope=baseline.scope, release_id=baseline.release_id,
        policy_version=scenario.constraints.policy_version, actions_by_entity=actions,
        source_snapshot_ids=baseline.source_snapshot_ids,
        baseline_content_hash=baseline.compute_canonical_hash(constraints=scenario.constraints, risk_penalty=100_000.0),
        solver_problem_hash=compute_solver_problem_hash(scenario.options_by_entity, scenario.constraints, 100_000.0, 2),
        receipt_hash="",
    )
    receipt = replace(receipt, receipt_hash=receipt.compute_receipt_hash())
    return compare_solver_against_management_baseline(
        options_by_entity=scenario.options_by_entity, constraints=scenario.constraints,
        solve_result=result, baseline=baseline, alternative_limit=2,
        approval_verifier=FixedManagementApprovalReceiptVerifier(
            receipts={receipt.receipt_id: receipt}, source_system="govern", principal_id="exec-1",
            principal_role="executive", clock=lambda: datetime(2026, 10, 2, tzinfo=UTC),
        ),
    )


@pytest.mark.parametrize("resource", ["labour_headcount", "construction_days", "equipment_units"])
def test_management_baseline_reports_individual_period_resource_violation(monkeypatch, resource) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    constraints = NetPlanConstraints(
        max_budget=100, enforce_multiperiod_sequencing=True,
        **{f"max_{resource}_by_period": {"2027Q1": 0}},
    )
    scenario = service.create_scenario(
        tenant_id="sim-resource", scenario_name="baseline-resource",
        planning_horizon="2026-10-01..2027-03-31", constraints=constraints,
        existing_stores=[{
            "store_id": "STR-A", "period_key": pk, "baseline_gross_margin": 100,
            "keep_risk": 0, "improve_risk": 0, "improve_cost": 1,
            resource: {"KEEP": 0, "IMPROVE": 1, "MOVE": 0, "EXIT": 0},
            "source_snapshot_ids": [f"sim-{pk}"],
        } for pk in ("2026Q4", "2027Q1")], correlation_id="sim-resource",
    )
    service.solve(scenario.scenario_id, alternative_limit=2)
    mip = planning.solve_network_plan(options_by_entity=scenario.options_by_entity, constraints=constraints, alternative_limit=2)
    comparison = _compare_raw_management_actions(scenario, mip, {
        "STR-A@2026Q4": NetworkAction.KEEP, "STR-A@2027Q1": NetworkAction.IMPROVE,
    })
    assert comparison.baseline_feasible is False
    assert comparison.baseline_constraint_violations == (f"max_{resource}_by_period.2027Q1",)
    assert comparison.approval_verified is True


def test_first_period_exit_raw_signature_replays_management_baseline(monkeypatch) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    service = NetPlanService(repository=InMemoryNetPlanRepository())
    scenario = service.create_scenario(
        tenant_id="sim-exit", scenario_name="first-exit", planning_horizon="2026-10-01..2027-03-31",
        constraints=NetPlanConstraints(
            max_budget=100, enforce_multiperiod_sequencing=True,
            min_action_counts={NetworkAction.EXIT: 1},
            max_action_counts={NetworkAction.KEEP: 0, NetworkAction.IMPROVE: 0, NetworkAction.MOVE: 0},
        ),
        existing_stores=[{
            "store_id": "STR-A", "period_key": pk, "baseline_gross_margin": 100,
            "source_snapshot_ids": [f"sim-{pk}"],
        } for pk in ("2026Q4", "2027Q1")], correlation_id="sim-exit",
    )
    cp = service.solve(scenario.scenario_id, alternative_limit=2).result
    mip = planning.solve_network_plan(options_by_entity=scenario.options_by_entity, constraints=scenario.constraints, alternative_limit=2)
    for result in (cp, mip):
        assert [(a.period_key, a.action) for a in result.selected_actions] == [("2026Q4", NetworkAction.EXIT)]
        actions = dict(optimizer._action_slot_key_pairs(
            result.selected_actions, is_multiperiod=optimizer._is_multiperiod_domain(scenario.options_by_entity)
        ))
        assert actions == {"STR-A@2026Q4": NetworkAction.EXIT}
        comparison = _compare_raw_management_actions(scenario, mip, actions)
        assert comparison.baseline_feasible is True
        assert comparison.baseline_constraint_violations == ()


def test_multiperiod_period_key_delimiter_rejected_and_at_in_entity_id_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    base_constraints = NetPlanConstraints(
        max_budget=100.0,
        enforce_lease_admissibility=False,
        enforce_multiperiod_sequencing=False,
    )

    with pytest.raises(ValueError, match="reserved delimiter '@'"):
        service.create_scenario(
            tenant_id="tenant-id-collision",
            scenario_name="bad-period-key",
            planning_horizon="2026-10-01..2027-03-31",
            constraints=base_constraints,
            existing_stores=[
                {
                    "store_id": "A",
                    "period_key": "P@Q",
                    "baseline_gross_margin": 100.0,
                    "keep_risk": 0.0,
                    "source_snapshot_ids": ["snap-a"],
                },
                {
                    "store_id": "A@P",
                    "period_key": "Q",
                    "baseline_gross_margin": 100.0,
                    "keep_risk": 0.0,
                    "source_snapshot_ids": ["snap-b"],
                },
            ],
            correlation_id="corr-bad-period-key",
        )

    with pytest.raises(ValueError, match="reserved delimiter '@'"):
        NetPlanConstraints(
            max_budget=100.0,
            max_budget_by_period={"P@Q": 50.0},
        )

    raw_bad = NetPlanScenario.create(
        tenant_id="tenant-id-collision",
        scenario_name="raw-bad-period-key",
        planning_horizon="2026-10-01..2027-03-31",
        options_by_entity={
            "A": (
                ActionOption(
                    entity_id="A",
                    action=NetworkAction.KEEP,
                    expected_gross_margin=100.0,
                    budget_cost=0.0,
                    risk_score=0.0,
                    period_key="P@Q",
                    source_snapshot_ids=("snap-a",),
                ),
            ),
            "A@P": (
                ActionOption(
                    entity_id="A@P",
                    action=NetworkAction.KEEP,
                    expected_gross_margin=100.0,
                    budget_cost=0.0,
                    risk_score=0.0,
                    period_key="Q",
                    source_snapshot_ids=("snap-b",),
                ),
            ),
        },
        constraints=base_constraints,
        correlation_id="corr-raw-bad-period-key",
    )
    with pytest.raises(production.NetPlanProductionInputError, match="reserved delimiter '@'"):
        production.NetPlanProductionExecutor().execute(raw_bad, alternative_limit=1)

    # Valid case: entity_id containing '@' with clean distinct period keys solves and signs uniquely.
    valid_scn = service.create_scenario(
        tenant_id="tenant-id-collision",
        scenario_name="valid-at-entity",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=base_constraints,
        existing_stores=[
            {
                "store_id": "A",
                "period_key": "P",
                "baseline_gross_margin": 100.0,
                "keep_risk": 0.0,
                "source_snapshot_ids": ["snap-a"],
            },
            {
                "store_id": "A@P",
                "period_key": "Q",
                "baseline_gross_margin": 100.0,
                "keep_risk": 0.0,
                "source_snapshot_ids": ["snap-b"],
            },
        ],
        correlation_id="corr-valid-at-entity",
    )
    solve = service.solve(valid_scn.scenario_id, alternative_limit=2)
    exec_res = production.NetPlanProductionExecutor().execute(
        valid_scn, alternative_limit=2
    ).result
    assert solve.result.to_dict() == exec_res.to_dict()
    assert solve.result.solver_status == "optimal"
    assert solve.result.expected_gross_margin == 200.0
    assert (
        validate_network_plan_solve_result(
            options_by_entity=valid_scn.options_by_entity,
            constraints=base_constraints,
            solve_result=solve.result,
            alternative_limit=None,
            expected_solver_version=solve.result.solver_version,
        )
        == ()
    )
    slot_keys = dict(optimizer._action_slot_key_pairs(
        solve.result.selected_actions, is_multiperiod=optimizer._is_multiperiod_domain(valid_scn.options_by_entity)
    ))
    assert set(slot_keys) == {"A@P", "A@P@Q"}
    assert optimizer._action_signature_for_actions(
        solve.result.selected_actions, is_multiperiod=optimizer._is_multiperiod_domain(valid_scn.options_by_entity)
    ) == (
        ("A@P", "KEEP"),
        ("A@P@Q", "KEEP"),
    )

    # Baseline comparison using the same slot keys verifies cleanly.
    mip_valid = planning.solve_network_plan(
        options_by_entity=valid_scn.options_by_entity,
        constraints=base_constraints,
        alternative_limit=2,
    )
    baseline = ManagementBaselineInput(
        baseline_id=valid_scn.scenario_id,
        baseline_name=valid_scn.scenario_name,
        scenario_id=valid_scn.scenario_id,
        actions_by_entity=slot_keys,
        approval_receipt_id="APR-AT-ENTITY-001",
        source_snapshot_ids=("snap-a", "snap-b"),
        scope="tenant:tenant-id-collision",
        release_id=valid_scn.planning_horizon,
    )
    problem_hash = compute_solver_problem_hash(
        valid_scn.options_by_entity,
        base_constraints,
        100_000.0,
        2,
    )
    receipt = ManagementApprovalReceipt(
        receipt_id="APR-AT-ENTITY-001",
        source_system="govern",
        principal_id="exec-1",
        principal_role="executive",
        decision="APPROVED",
        approval_reference_id="GOV-AT-ENTITY-001",
        issued_at="2026-10-01T00:00:00Z",
        expires_at="2027-10-01T00:00:00Z",
        scenario_id=valid_scn.scenario_id,
        baseline_id=valid_scn.scenario_id,
        baseline_name=valid_scn.scenario_name,
        scope=baseline.scope,
        release_id=baseline.release_id,
        policy_version=base_constraints.policy_version,
        actions_by_entity=slot_keys,
        source_snapshot_ids=("snap-a", "snap-b"),
        baseline_content_hash=baseline.compute_canonical_hash(
            constraints=base_constraints, risk_penalty=100_000.0
        ),
        solver_problem_hash=problem_hash,
        receipt_hash="",
    )
    receipt = replace(receipt, receipt_hash=receipt.compute_receipt_hash())
    comparison = compare_solver_against_management_baseline(
        options_by_entity=valid_scn.options_by_entity,
        constraints=base_constraints,
        solve_result=mip_valid,
        baseline=baseline,
        alternative_limit=2,
        approval_verifier=FixedManagementApprovalReceiptVerifier(
            receipts={receipt.receipt_id: receipt},
            source_system="govern",
            principal_id="exec-1",
            principal_role="executive",
            clock=lambda: datetime(2026, 10, 2, tzinfo=UTC),
        ),
    )
    assert comparison.baseline_feasible is True
    assert comparison.baseline_constraint_violations == ()
    assert comparison.business_uat_status == BUSINESS_UAT_VERIFIED

    # Single-period entity_id containing '@' preserves single-period signature contract.
    single_at = service.create_scenario(
        tenant_id="tenant-id-collision",
        scenario_name="single-at-entity",
        planning_horizon="2026Q4",
        constraints=base_constraints,
        existing_stores=[
            {
                "store_id": "A@P",
                "baseline_gross_margin": 100.0,
                "keep_risk": 0.0,
                "source_snapshot_ids": ["snap-a"],
            }
        ],
        correlation_id="corr-single-at-entity",
    )
    single_solve = service.solve(single_at.scenario_id, alternative_limit=2)
    assert single_solve.result.solver_status == "optimal"
    assert single_solve.result.expected_gross_margin == 100.0
    assert optimizer._action_signature_for_actions(
        single_solve.result.selected_actions, is_multiperiod=optimizer._is_multiperiod_domain(single_at.options_by_entity)
    ) == (
        ("A@P", "KEEP"),
    )


_PERIOD_CAPS = {
    "max_budget_by_period": {"2026Q4": 100_000.0, "2027Q1": 50_000.0},
    "max_construction_days_by_period": {"2026Q4": 10.0, "2027Q1": 10.0},
    "max_equipment_units_by_period": {"2026Q4": 5.0, "2027Q1": 5.0},
    "max_labour_headcount_by_period": {"2026Q4": 5.0, "2027Q1": 5.0},
}


def _reloaded_without(tmp_path, scenario: NetPlanScenario, *fields: str):
    """Persist ``scenario`` as a release without ``fields`` did, then reopen it."""
    state = {k: v for k, v in scenario.constraints.__dict__.items() if k not in fields}
    historical = object.__new__(NetPlanConstraints)
    historical.__dict__.update(state)
    path = str(tmp_path / "netplan.sqlite3")
    engine = SqliteEngine(path)
    DurableNetPlanRepository(SqliteDocumentStore(engine)).save_scenario(
        replace(scenario, constraints=historical)
    )
    engine.close()
    return SqliteEngine(path)


def _capped_options():
    return {
        "store-a": tuple(
            ActionOption(
                "store-a",
                action,
                margin,
                cost,
                0.1,
                construction_days=days,
                equipment_units=1.0,
                labour_headcount=1.0,
                period_key=period,
                source_snapshot_ids=("store-a-live",),
            )
            for period in ("2026Q4", "2027Q1")
            for action, margin, cost, days in (
                (NetworkAction.KEEP, 100_000.0, 0.0, 0.0),
                (NetworkAction.IMPROVE, 180_000.0, 60_000.0, 8.0),
            )
        )
    }


def test_single_period_constraints_saved_before_period_caps_keep_their_hash(tmp_path) -> None:
    options = {
        "store-a": (
            ActionOption("store-a", NetworkAction.KEEP, 100_000.0, 0.0, 0.1),
            ActionOption("store-a", NetworkAction.IMPROVE, 180_000.0, 60_000.0, 0.2),
        )
    }
    constraints = NetPlanConstraints(max_budget=80_000.0, max_average_risk=0.5)
    scenario = _multiperiod_scenario(options, constraints)
    engine = _reloaded_without(
        tmp_path, scenario, "enforce_multiperiod_sequencing", *_PERIOD_CAPS
    )
    try:
        restored = DurableNetPlanRepository(SqliteDocumentStore(engine)).get_scenario(
            scenario.scenario_id
        )
    finally:
        engine.close()

    assert restored == scenario
    for name in _PERIOD_CAPS:
        assert getattr(restored.constraints, name) == {}
        assert name not in restored.constraints.to_dict()
    assert restored.constraints.has_period_caps is False
    assert restored.constraints.sequencing_constraint_active is False
    assert restored.constraints.modelled_classes() == (ConstraintClass.CAPITAL,)
    # Recorded by the release that preceded the period caps, not by this code.
    assert (
        compute_solver_problem_hash(options, restored.constraints, 100_000.0, 3)
        == "6aabe1385359457e3f15021d048d6449da1eebacaf3e42dcb6cb44dc900bee95"
    )


@pytest.mark.parametrize("missing", _PERIOD_CAPS)
def test_partly_missing_period_caps_keep_the_recorded_ones_and_replay(tmp_path, missing) -> None:
    recorded = {name: caps for name, caps in _PERIOD_CAPS.items() if name != missing}
    scenario = _multiperiod_scenario(
        _capped_options(),
        NetPlanConstraints(
            max_budget=150_000.0,
            max_construction_days=20.0,
            enforce_multiperiod_sequencing=True,
            **recorded,
        ),
    )
    engine = _reloaded_without(tmp_path, scenario, missing)
    try:
        repository = DurableNetPlanRepository(SqliteDocumentStore(engine))
        restored = repository.get_scenario(scenario.scenario_id)
        assert restored == scenario
        assert getattr(restored.constraints, missing) == {}
        for name, caps in recorded.items():
            assert getattr(restored.constraints, name) == caps

        solve = NetPlanService(repository=repository).solve(
            scenario.scenario_id, alternative_limit=1
        )
        persisted = repository.get_solve(scenario.scenario_id)
    finally:
        engine.close()

    expected = optimizer.solve_network_plan(
        options_by_entity=scenario.options_by_entity,
        constraints=scenario.constraints,
        alternative_limit=1,
        isolate_process=False,
    )
    assert solve.result == persisted.result == expected
    assert persisted.is_stale(restored) is False
    assert validate_network_plan_solve_result(
        options_by_entity=restored.options_by_entity,
        constraints=restored.constraints,
        solve_result=persisted.result,
        alternative_limit=1,
    ) == ()
    # Q1 can afford no IMPROVE only while its recorded budget cap still binds.
    improved = {
        option.period_key
        for option in persisted.result.selected_actions
        if option.action is NetworkAction.IMPROVE
    }
    assert improved == (
        {"2026Q4", "2027Q1"} if missing == "max_budget_by_period" else {"2026Q4"}
    )

    # Reloading history relaxes nothing about new input.
    with pytest.raises(ValueError, match=missing):
        replace(restored.constraints, **{missing: {"2026Q4": -1.0}})
    with pytest.raises(ValueError, match=missing):
        NetPlanConstraints.from_mapping({"max_budget": 1.0, missing: ["2026Q4"]})


def _keep(entity_id: str, period_key: str = "", **fields) -> ActionOption:
    return ActionOption(
        entity_id, NetworkAction.KEEP, 100_000.0, 0.0, 0.1, period_key=period_key, **fields
    )


def _solved_before_domain_rules(options) -> tuple[NetPlanScenario, ScenarioSolveRecord]:
    clean = {"store-a": (_keep("store-a"),)}
    constraints = NetPlanConstraints(max_budget=80_000.0)
    solve = ScenarioSolveRecord(
        scenario_id="old",
        result=optimizer.solve_network_plan(
            options_by_entity=clean, constraints=constraints, isolate_process=False
        ),
        solved_at=datetime(2026, 11, 1, tzinfo=UTC),
        problem_hash="0" * 64,
    )
    return _multiperiod_scenario(options, constraints), solve


# One consistent domain per rule added after scenarios had been persisted.
_REFUSED_BY_LATER_RULES = {
    "padded": {" store-a ": (_keep(" store-a "),)},
    "blank": {" ": (_keep(" "),)},
    "destination": {"store-a": (_keep("store-a", destination_site_id=" site-1 "),)},
    "blank-period": {"store-a": (_keep("store-a", "  "),)},
    "delimiter": {"store-a": (_keep("store-a", "2026Q4@x"),)},
    "mixed-blank": {"store-a": (_keep("store-a", "2026Q4"),), "store-b": (_keep("store-b"),)},
    "mixed-opaque": {
        "store-a": (_keep("store-a", "2026Q4"),), "store-b": (_keep("store-b", "wave-1"),)
    },
    "alias": {
        "store-a": (_keep("store-a", "2026Q4"),), "store-b": (_keep("store-b", "2026-Q4"),)
    },
    "overlap": {
        "store-a": (_keep("store-a", "2026Q4"),),
        "store-b": (_keep("store-b", "2026-11-01..2027-01-31"),),
    },
}


@pytest.mark.parametrize(
    "options", _REFUSED_BY_LATER_RULES.values(), ids=_REFUSED_BY_LATER_RULES.keys()
)
def test_solve_is_stale_when_later_domain_rules_refuse_its_stored_options(options) -> None:
    scenario, solve = _solved_before_domain_rules(options)
    payload = scenario.to_dict()
    assert list(payload["options_by_entity"]) == list(options)
    for entity, stored_options in options.items():
        assert [item["entity_id"] for item in payload["options_by_entity"][entity]] == [
            option.entity_id for option in stored_options
        ]
    assert solve.is_stale(scenario) is True
    assert replace(solve, problem_hash="").is_stale(scenario) is True
    assert (
        replace(solve, model_version="netplan-network-baseline-v0").is_stale(scenario)
        is True
    )
    assert scenario.options_by_entity == options
    # The same options stay refused as new input, before and after hashing.
    with pytest.raises(ValueError):
        compute_solver_problem_hash(options, scenario.constraints, 100_000.0)
    with pytest.raises(ValueError):
        optimizer.solve_network_plan(
            options_by_entity=options, constraints=scenario.constraints, isolate_process=False
        )


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"store-a": (_keep("store-b"),)}, "does not match domain"),
        ({"store-a": (_keep("store-a"), _keep("store-a"))}, "duplicate"),
    ],
)
def test_staleness_does_not_hide_an_inconsistent_stored_domain(options, message) -> None:
    scenario, solve = _solved_before_domain_rules(options)
    for check, args in (
        (scenario.to_dict, ()),
        (solve.is_stale, (scenario,)),
        (replace(solve, problem_hash="").is_stale, (scenario,)),
        (replace(solve, model_version="netplan-network-baseline-v0").is_stale, (scenario,)),
    ):
        with pytest.raises(ValueError, match=message) as refused:
            check(*args)
        assert not isinstance(refused.value, OptionDomainContractError)


def _in_every_order(options):
    """The same domain with its entities, its options, or both reversed."""
    for reverse_entities in (False, True):
        for reverse_options in (False, True):
            yield {
                entity: options[entity][::-1] if reverse_options else options[entity]
                for entity in sorted(options, reverse=reverse_entities)
            }


def _assert_corrupt_not_stale(options, message) -> None:
    for ordered in _in_every_order(options):
        scenario, solve = _solved_before_domain_rules(ordered)
        for check, args in (
            (scenario.to_dict, ()),
            (solve.is_stale, (scenario,)),
            (replace(solve, problem_hash="").is_stale, (scenario,)),
            (replace(solve, model_version="netplan-network-baseline-v0").is_stale, (scenario,)),
            (optimizer._validate_option_domain, (ordered,)),
        ):
            with pytest.raises(ValueError, match=message) as refused:
                check(*args)
            assert not isinstance(refused.value, OptionDomainContractError)


@pytest.mark.parametrize("rule", _REFUSED_BY_LATER_RULES)
def test_a_later_rule_never_hides_an_inconsistent_stored_domain(rule) -> None:
    options = _REFUSED_BY_LATER_RULES[rule]
    stray = _keep("store-z")
    # The defect sits in the entity that breaks the later rule, or in a clean
    # entity checked before or after it.
    for entity, (kept,) in options.items():
        _assert_corrupt_not_stale({**options, entity: (kept, stray)}, "does not match domain")
        _assert_corrupt_not_stale({**options, entity: (kept, kept)}, "duplicate")
    for entity in ("", "zz"):
        clean = replace(kept, entity_id=entity, destination_site_id=None)
        _assert_corrupt_not_stale({**options, entity: (clean, stray)}, "does not match domain")
        _assert_corrupt_not_stale({**options, entity: (clean, clean)}, "duplicate")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({" a ": (_keep(" a ", "2026Q4"), _keep(" a ", "2027Q1"))}, "whitespace"),
        ({"a": (_keep("a"), _keep("a", "2026Q4"))}, "mixed blank"),
        ({"a": (_keep("a", "2026Q4"), _keep("a", "2026-Q4"))}, "aliases"),
        ({"a": (_keep("a", "2026Q4"), _keep("a", "wave-1"))}, "mixed calendar"),
        ({"a": (_keep("a", "2026Q4@x"), _keep("a", "2027Q1"))}, "reserved delimiter"),
        ({" a ": (_keep(" a "),), "b": (_keep("b"), _keep("b", "2026Q4"))}, "whitespace"),
    ],
    ids=["padded", "mixed-blank", "alias", "mixed-opaque", "delimiter", "other-entity"],
)
def test_an_action_repeated_across_periods_was_never_an_earlier_contract(options, message) -> None:
    # Before the period rules an entity had one option per action, whatever its
    # period: no release accepted these, so they are corrupt rather than old.
    _assert_corrupt_not_stale(options, message)


def test_an_action_repeated_across_valid_periods_still_solves_and_replays() -> None:
    options = {"a": (_keep("a", "2026Q4"), _keep("a", "2027Q1"))}
    constraints = NetPlanConstraints(max_budget=80_000.0)
    digest = compute_solver_problem_hash(options, constraints, 100_000.0)
    _, solve = _solved_before_domain_rules({"store-a": (_keep("store-a"),)})
    scenario = _multiperiod_scenario(options, constraints)
    payload = scenario.to_dict()
    assert [item["period_key"] for item in payload["options_by_entity"]["a"]] == [
        "2026Q4",
        "2027Q1",
    ]
    solve = replace(solve, alternative_limit=3, problem_hash=digest)
    assert solve.is_stale(scenario) is False
    assert solve.is_stale(replace(scenario, constraints=replace(constraints, max_budget=1.0)))
    solved = optimizer.solve_network_plan(
        options_by_entity=options,
        constraints=constraints,
        alternative_limit=1,
        isolate_process=False,
    )
    assert (
        validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=constraints,
            solve_result=solved,
            alternative_limit=1,
        )
        == ()
    )


def _arrow_store_lease(
    site_id: str,
    snap: str,
    expiry: date,
) -> StoreLeaseContract:
    return StoreLeaseContract(
        store_id=site_id,
        lease_contract_id=f"LC-{snap}",
        lease_start_date=date(2024, 1, 1),
        lease_expiry_date=expiry,
        monthly_rent=10_000.0,
        deposit_amount=0.0,
        break_clause_allowed=True,
        break_notice_months=0,
        early_termination_penalty=0.0,
        restoration_cost_estimate=0.0,
        landlord_consent_status=LandlordConsentStatus.APPROVED,
        alteration_permitted=True,
        source_system="MANUAL_VERIFIED_EXPORT",
        source_snapshot_id=snap,
        is_simulated=False,
    )


def _arrow_candidate_lease(
    site_id: str,
    snap: str,
    available_from: date,
    signing_deadline: date,
) -> CandidateSiteLeaseTerms:
    return CandidateSiteLeaseTerms(
        candidate_site_id=site_id,
        listing_id=f"LST-{snap}",
        available_from=available_from,
        available_to=None,
        signing_deadline=signing_deadline,
        expected_monthly_rent=10_000.0,
        security_deposit=0.0,
        fitout_grace_days=30,
        zoning_commercial_permitted=True,
        source_feed_id="PARTNER_FEED_EXPANSION",
        source_snapshot_id=snap,
        is_simulated=False,
    )


def _arrow_lease_bundle() -> tuple[dict[str, StoreLeaseContract], dict[str, CandidateSiteLeaseTerms]]:
    return (
        {
            "A": _arrow_store_lease("A", "sl-a", date(2027, 6, 30)),
            "A -> B": _arrow_store_lease("A -> B", "sl-ab", date(2027, 6, 30)),
        },
        {
            "A -> B": _arrow_candidate_lease("A -> B", "cl-ab", date(2026, 10, 1), date(2026, 12, 31)),
            "C -> D": _arrow_candidate_lease("C -> D", "cl-cd", date(2027, 1, 1), date(2027, 3, 31)),
        },
    )


def _arrow_period_stores(
    *,
    p2_action: NetworkAction = NetworkAction.MOVE,
    p2_dest: str | None = "C -> D",
) -> list[dict[str, object]]:
    # Tune margins so P1 selects MOVE (A -> "A -> B") and P2 selects the requested action.
    p2_store: dict[str, object] = {
        "store_id": "A",
        "period_key": "2027Q1",
        "baseline_gross_margin": 1_000.0 if p2_action is NetworkAction.KEEP else 100.0,
        "improve_gross_margin_uplift": 1_000.0 if p2_action is NetworkAction.IMPROVE else 10.0,
        "improve_cost": 10.0,
        "move_gross_margin_uplift": 1_000.0 if p2_action is NetworkAction.MOVE else 10.0,
        "move_cost": 20.0,
        "exit_cost": 0.0,
        "keep_risk": 0.1,
        "improve_risk": 0.1,
        "move_risk": 0.1,
        "exit_risk": 0.1,
        "source_snapshot_ids": ["snap-p2"],
    }
    if p2_dest is not None:
        p2_store["move_destination_site_id"] = p2_dest
    return [
        {
            "store_id": "A",
            "period_key": "2026Q4",
            "baseline_gross_margin": 100.0,
            "improve_gross_margin_uplift": 10.0,
            "improve_cost": 10.0,
            "move_gross_margin_uplift": 1_000.0,
            "move_cost": 20.0,
            "move_destination_site_id": "A -> B",
            "exit_cost": 0.0,
            "keep_risk": 0.1,
            "improve_risk": 0.1,
            "move_risk": 0.1,
            "exit_risk": 0.1,
            "source_snapshot_ids": ["snap-p1"],
        },
        p2_store,
    ]


def test_evaluate_move_binds_explicit_arrow_endpoints_and_rejects_ambiguous_legacy() -> None:
    checker = LeaseAdmissibilityChecker()
    store_leases, cand_leases = _arrow_lease_bundle()
    s_a, s_ab = store_leases["A"], store_leases["A -> B"]
    c_cd = cand_leases["C -> D"]
    window = dict(evaluation_date=date(2027, 1, 1), horizon_end=date(2027, 3, 31))

    dual = checker.evaluate_move(
        s_ab, c_cd, source_entity_id="A -> B", destination_entity_id="C -> D", **window
    )
    assert dual.is_admissible is True
    assert dual.entity_id == "A -> B -> C -> D"

    for label, src, dst, dest_id in (
        ("source-only", s_ab, None, "C -> D"),
        ("dest-only", None, c_cd, "C -> D"),
        ("neither", None, None, "C -> D"),
        ("unassigned", s_ab, None, "unassigned-destination"),
    ):
        missing = checker.evaluate_move(
            src, dst, source_entity_id="A -> B", destination_entity_id=dest_id, **window
        )
        assert missing.status is LeaseAdmissibilityStatus.UNMEASURED, label
        assert missing.is_admissible is False, label
        assert missing.entity_id == f"A -> B -> {dest_id}", label

    with pytest.raises(ValueError, match="does not match expected source"):
        checker.evaluate_move(
            s_a, c_cd, source_entity_id="A -> B", destination_entity_id="C -> D", **window
        )
    with pytest.raises(ValueError, match="does not match expected destination"):
        checker.evaluate_move(
            s_ab,
            cand_leases["A -> B"],
            source_entity_id="A -> B",
            destination_entity_id="C -> D",
            **window,
        )
    with pytest.raises(ValueError, match="does not match expected endpoints"):
        checker.evaluate_move(
            s_ab,
            c_cd,
            entity_id="A -> B -> WRONG",
            source_entity_id="A -> B",
            destination_entity_id="C -> D",
            **window,
        )
    with pytest.raises(ValueError, match="non-empty"):
        checker.evaluate_move(s_ab, c_cd, source_entity_id="   ", **window)

    # Legacy entity_id-only callers: unambiguous single-arrow and concrete dual-side match pass;
    # ambiguous multi-arrow with mismatch or missing lease fails closed instead of first-splitting.
    single = checker.evaluate_move(s_a, c_cd, entity_id="A -> C -> D", **window)
    assert single.is_admissible is True
    assert single.entity_id == "A -> C -> D"
    concrete_multi = checker.evaluate_move(s_ab, c_cd, entity_id="A -> B -> C -> D", **window)
    assert concrete_multi.is_admissible is True
    assert concrete_multi.entity_id == "A -> B -> C -> D"
    with pytest.raises(ValueError, match="do not match expected entity_id"):
        checker.evaluate_move(s_a, c_cd, entity_id="A -> B -> C -> D", **window)
    with pytest.raises(ValueError, match="does not match expected destination"):
        checker.evaluate_move(
            s_a, cand_leases["A -> B"], entity_id="A -> B -> C -> D", **window
        )
    with pytest.raises(ValueError, match="does not match expected source"):
        checker.evaluate_move(
            _arrow_store_lease("WRONG", "sl-wrong", date(2027, 6, 30)),
            c_cd,
            entity_id="A -> B -> C -> D",
            **window,
        )
    with pytest.raises(ValueError, match="multiple ' -> ' delimiters"):
        checker.evaluate_move(s_ab, None, entity_id="A -> B -> C -> D", **window)
    with pytest.raises(ValueError, match="multiple ' -> ' delimiters"):
        checker.evaluate_move(None, c_cd, entity_id="A -> B -> C -> D", **window)


@pytest.mark.parametrize(
    "p2_action",
    [NetworkAction.MOVE, NetworkAction.KEEP, NetworkAction.IMPROVE, NetworkAction.EXIT],
)
def test_formal_multiperiod_arrow_move_with_real_leases_solves_and_replays_both_solvers(
    p2_action: NetworkAction,
) -> None:
    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    store_leases, cand_leases = _arrow_lease_bundle()
    # Pin P1=MOVE and P2=p2_action via explicit action counts so margins never tie-break unexpectedly.
    min_counts = (
        {NetworkAction.MOVE: 2}
        if p2_action is NetworkAction.MOVE
        else {NetworkAction.MOVE: 1, p2_action: 1}
    )
    constraints = NetPlanConstraints(
        max_budget=500_000.0,
        enforce_lease_admissibility=True,
        min_action_counts=min_counts,
    )
    scenario = service.create_scenario(
        tenant_id="tenant-arrow",
        scenario_name=f"arrow-move-{p2_action.value}",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=_arrow_period_stores(p2_action=p2_action),
        store_leases=store_leases,
        candidate_leases=cand_leases,
        scenario_id=f"arrow-move-{p2_action.value}",
        correlation_id=f"corr-arrow-{p2_action.value}",
    )

    p2_target = next(
        opt
        for opt in scenario.options_by_entity["A"]
        if opt.period_key == "2027Q1"
        and opt.action is p2_action
        and optimizer._lease_source_site_id(opt) == "A -> B"
    )
    assert p2_target.lease_admissibility is not None
    assert p2_target.lease_admissibility.is_admissible is True
    assert optimizer._option_is_lease_admissible(p2_target, constraints) is True
    expected_entity_id = "A -> B -> C -> D" if p2_action is NetworkAction.MOVE else "A -> B"
    assert p2_target.lease_admissibility.entity_id == expected_entity_id

    mip_result = optimizer.solve_network_plan(
        options_by_entity=scenario.options_by_entity,
        constraints=constraints,
        alternative_limit=2,
        isolate_process=False,
    )
    cpsat_result = production.NetPlanProductionExecutor().execute(
        scenario, alternative_limit=2
    ).result
    for solver_name, result in (("mip", mip_result), ("cpsat", cpsat_result)):
        assert result.solver_status == STATUS_OPTIMAL, solver_name
        assert result.infeasible is False, solver_name
        by_period = {opt.period_key: opt for opt in result.selected_actions}
        assert by_period["2026Q4"].action is NetworkAction.MOVE, solver_name
        assert by_period["2026Q4"].destination_site_id == "A -> B", solver_name
        assert by_period["2027Q1"].action is p2_action, solver_name
        assert optimizer._lease_source_site_id(by_period["2027Q1"]) == "A -> B", solver_name
        assert (
            validate_network_plan_solve_result(
                options_by_entity=scenario.options_by_entity,
                constraints=constraints,
                solve_result=result,
                alternative_limit=2,
                expected_solver_version=result.solver_version,
            )
            == ()
        ), solver_name


@pytest.mark.parametrize(
    ("evidence_mode", "p2_dest"),
    [
        ("none", "C -> D"),
        ("source_only", "C -> D"),
        ("dest_only", "C -> D"),
        ("none", None),
        ("dual_unassigned_p2", None),
    ],
)
def test_formal_multiperiod_arrow_move_missing_evidence_stays_readable_and_infeasible(
    evidence_mode: str,
    p2_dest: str | None,
) -> None:
    store_leases_all, cand_leases_all = _arrow_lease_bundle()
    if evidence_mode == "none":
        store_leases, cand_leases = {}, {}
    elif evidence_mode == "source_only":
        store_leases, cand_leases = {"A -> B": store_leases_all["A -> B"]}, {}
    elif evidence_mode == "dest_only":
        store_leases, cand_leases = {}, {"C -> D": cand_leases_all["C -> D"]}
    else:
        store_leases, cand_leases = store_leases_all, {"A -> B": cand_leases_all["A -> B"]}

    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    constraints = NetPlanConstraints(max_budget=500_000.0, enforce_lease_admissibility=True)
    scenario = service.create_scenario(
        tenant_id="tenant-arrow-missing",
        scenario_name=f"arrow-missing-{evidence_mode}",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=_arrow_period_stores(p2_action=NetworkAction.MOVE, p2_dest=p2_dest),
        store_leases=store_leases,
        candidate_leases=cand_leases,
        scenario_id=f"arrow-missing-{evidence_mode}-{p2_dest is None}",
        correlation_id="corr-arrow-missing",
    )

    p2_moves = [
        opt
        for opt in scenario.options_by_entity["A"]
        if opt.period_key == "2027Q1" and opt.action is NetworkAction.MOVE
    ]
    expected_label = p2_dest if p2_dest is not None else "unassigned-destination"
    expected_move_ids = [f"A -> {expected_label}", f"A -> B -> {expected_label}"]
    assert [opt.lease_admissibility.entity_id for opt in p2_moves] == expected_move_ids
    assert [optimizer._lease_source_site_id(opt) for opt in p2_moves] == ["A", "A -> B"]
    assert all(not optimizer._option_is_lease_admissible(opt, constraints) for opt in p2_moves)
    assert scenario.to_dict()["options_by_entity"]["A"]

    solved = service.solve(scenario.scenario_id, alternative_limit=2)
    assert (
        validate_network_plan_solve_result(
            options_by_entity=scenario.options_by_entity,
            constraints=constraints,
            solve_result=solved.result,
            alternative_limit=2,
            expected_solver_version=solved.result.solver_version,
        )
        == ()
    )
    if evidence_mode == "dual_unassigned_p2":
        assert solved.result.infeasible is False
        assert all(
            not (opt.period_key == "2027Q1" and opt.action is NetworkAction.MOVE)
            for opt in solved.result.selected_actions
        )
    else:
        assert solved.result.infeasible is True
        with pytest.raises((InvalidNetPlanTransitionError, NetPlanApprovalError)):
            service.decide(
                scenario.scenario_id,
                actor_id="approver",
                reason="cannot approve infeasible unmeasured draft",
            )


def test_arrow_move_rejects_wrong_binding_duplicates_and_illegal_transitions() -> None:
    store_leases, cand_leases = _arrow_lease_bundle()
    constraints = NetPlanConstraints(max_budget=500_000.0, enforce_lease_admissibility=True)
    repo = InMemoryNetPlanRepository()
    service = NetPlanService(repository=repo)
    base = service.create_scenario(
        tenant_id="tenant-arrow-reject",
        scenario_name="arrow-reject",
        planning_horizon="2026-10-01..2027-03-31",
        constraints=constraints,
        existing_stores=_arrow_period_stores(p2_action=NetworkAction.MOVE),
        store_leases=store_leases,
        candidate_leases=cand_leases,
        scenario_id="arrow-reject",
        correlation_id="corr-arrow-reject",
    )
    opts = base.options_by_entity["A"]
    p2_move_ab = next(
        opt
        for opt in opts
        if opt.period_key == "2027Q1"
        and opt.action is NetworkAction.MOVE
        and optimizer._lease_source_site_id(opt) == "A -> B"
    )
    p2_move_a = next(
        opt
        for opt in opts
        if opt.period_key == "2027Q1"
        and opt.action is NetworkAction.MOVE
        and optimizer._lease_source_site_id(opt) == "A"
    )
    p2_keep_ab = next(
        opt
        for opt in opts
        if opt.period_key == "2027Q1"
        and opt.action is NetworkAction.KEEP
        and optimizer._lease_source_site_id(opt) == "A -> B"
    )
    p1_move_ab = next(
        opt for opt in opts if opt.period_key == "2026Q4" and opt.action is NetworkAction.MOVE
    )
    p1_exit_a = next(
        opt for opt in opts if opt.period_key == "2026Q4" and opt.action is NetworkAction.EXIT
    )

    # Wrong binding on MOVE (mismatched destination, non-exact suffix, empty source, unassigned dest)
    for bad_id, bad_dest, expected_src in (
        ("A -> B -> WRONG", "C -> D", None),
        ("A -> BC", "C", None),
        (" -> C -> D", "C -> D", None),
        ("A -> B -> unassigned-destination", None, "A -> B"),
    ):
        bad_opt = replace(
            p2_move_ab,
            destination_site_id=bad_dest,
            lease_admissibility=replace(p2_move_ab.lease_admissibility, entity_id=bad_id),
        )
        assert optimizer._lease_source_site_id(bad_opt) == expected_src
        assert optimizer._option_is_lease_admissible(bad_opt, constraints) is False

    # Empty lease entity_id on KEEP/IMPROVE/EXIT stays inadmissible
    empty_keep = replace(
        p2_keep_ab,
        lease_admissibility=replace(p2_keep_ab.lease_admissibility, entity_id="   "),
    )
    assert optimizer._option_is_lease_admissible(empty_keep, constraints) is False

    # Wrong-source KEEP after MOVE (A -> B carrying A) and illegal post-EXIT transition are infeasible
    wrong_src_domain = {
        "A": (
            p1_move_ab,
            replace(
                p2_keep_ab,
                lease_admissibility=replace(p2_keep_ab.lease_admissibility, entity_id="A"),
            ),
        )
    }
    wrong_src_solve = optimizer.solve_network_plan(
        options_by_entity=wrong_src_domain,
        constraints=constraints,
        alternative_limit=1,
        isolate_process=False,
    )
    assert wrong_src_solve.infeasible is True
    assert validate_network_plan_solve_result(
        options_by_entity=wrong_src_domain,
        constraints=constraints,
        solve_result=wrong_src_solve,
        alternative_limit=1,
    ) == ()

    post_exit_domain = {"A": (p1_exit_a, p2_keep_ab)}
    assert optimizer._has_state_continuity_violation(
        (p1_exit_a, p2_keep_ab), post_exit_domain, constraints=constraints
    ) is True

    # True duplicates (plain and arrow-prefixed) and corrupt-under-legacy-rule raise plain ValueError
    _assert_corrupt_not_stale({"A": (p2_move_a, p2_move_a)}, "duplicate")
    _assert_corrupt_not_stale({"A": (p2_move_ab, p2_move_ab)}, "duplicate")
    _assert_corrupt_not_stale(
        {" P ": (_keep(" P ", "2027Q1"),), "A": (p2_move_a, p2_move_ab, _keep("Z", "2027Q1"))},
        "does not match domain",
    )
    _assert_corrupt_not_stale(
        {" P ": (_keep(" P ", "2027Q1"),), "A": (p2_move_a, p2_move_ab, p2_move_ab)},
        "duplicate",
    )
