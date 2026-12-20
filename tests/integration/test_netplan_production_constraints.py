"""The production solver has to honour the same constraints as the other one.

There are two solvers. `solver/netplan/optimizer.py` builds a pywraplp MIP;
`modules/netplan/application/production.py::_solve_ortools_cp_sat` builds a
CP-SAT model, and `NetPlanService` routes production solves through the second
one when `production_required` is set.

ODP-FR-NET-002's new resource, coverage and dilution constraints went into the
first and not the second. Every test asserting them passed, because they all
exercised the path production does not take. Codex2 found it in review with a
direct CP-SAT repro: two 40-day OPEN options against `max_construction_days=50`
came back with both selected and no constraint classes declared at all.

That is the same defect this whole branch catalogues -- a guarantee added to a
path the runtime does not use -- committed inside the change that catalogues
it. These tests exist so the two solvers cannot drift apart again silently:
each one runs the *production* entry point, not the library.
"""

from __future__ import annotations

import pytest

from modules.netplan.application.production import (
    NETPLAN_PRODUCTION_SOLVER_VERSION,
    NetPlanProductionExecutionError,
    NetPlanProductionExecutor,
    NetPlanProductionInputError,
)
from modules.netplan.domain.planning import NetPlanScenario, NetPlanScenarioStatus
from solver.netplan import STATUS_INFEASIBLE, STATUS_OPTIMAL, validate_network_plan_solve_result
from solver.netplan.model import (
    ActionOption,
    ConstraintClass,
    NetPlanConstraints,
    NetworkAction,
)

pytest.importorskip("ortools", reason="the production solver needs OR-Tools CP-SAT")

from datetime import UTC, datetime  # noqa: E402
from typing import Any  # noqa: E402


def _option(
    entity: str,
    action: NetworkAction = NetworkAction.OPEN,
    *,
    gm: float = 500_000.0,
    cost: float = 100_000.0,
    **resources: object,
) -> ActionOption:
    return ActionOption(
        entity_id=entity,
        action=action,
        expected_gross_margin=gm,
        budget_cost=cost,
        risk_score=0.2,
        capacity_delta=1,
        # The production executor refuses an option with no provenance, which is
        # correct and unrelated to what these tests exercise.
        source_snapshot_ids=("snap-2026-09",),
        **resources,  # type: ignore[arg-type]
    )


def _scenario(
    options: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    *,
    planning_horizon: str = "2026Q4",
):
    return NetPlanScenario(
        scenario_id="scn-1",
        tenant_id="tenant-a",
        scenario_name="production constraint coverage",
        planning_horizon=planning_horizon,
        options_by_entity=options,
        constraints=constraints,
        status=NetPlanScenarioStatus.DRAFT,
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
        correlation_id="corr-1",
    )


def _solve(
    options,
    constraints,
    *,
    planning_horizon: str = "2026Q4",
):
    return (
        NetPlanProductionExecutor()
        .execute(_scenario(options, constraints, planning_horizon=planning_horizon), alternative_limit=3)
        .result
    )


class TestTheProductionSolverHonoursTheResourceCaps:
    def test_construction_capacity_binds_in_the_production_path(self) -> None:
        """Codex2's repro, kept as a test.

        Two openings the budget affords and a construction pool that fits one.
        Before the fix the CP-SAT model had no construction constraint at all
        and returned both.
        """
        options = {
            "site-a": (
                _option("site-a", construction_days=40.0),
                _option("site-a", NetworkAction.KEEP, gm=10_000.0, cost=0.0, construction_days=0.0),
            ),
            "site-b": (
                _option("site-b", construction_days=40.0),
                _option("site-b", NetworkAction.KEEP, gm=10_000.0, cost=0.0, construction_days=0.0),
            ),
        }
        result = _solve(
            options, NetPlanConstraints(max_budget=1_000_000.0, max_construction_days=50.0)
        )
        used = sum(a.construction_days or 0.0 for a in result.selected_actions)
        assert used <= 50.0
        assert sum(1 for a in result.selected_actions if a.action is NetworkAction.OPEN) == 1

    def test_equipment_and_labour_bind_in_the_production_path(self) -> None:
        options = {
            "site-a": (
                _option("site-a", equipment_units=6.0, labour_headcount=8.0),
                _option(
                    "site-a", NetworkAction.KEEP, gm=10_000.0, cost=0.0,
                    equipment_units=0.0, labour_headcount=0.0,
                ),
            ),
            "site-b": (
                _option("site-b", equipment_units=6.0, labour_headcount=8.0),
                _option(
                    "site-b", NetworkAction.KEEP, gm=10_000.0, cost=0.0,
                    equipment_units=0.0, labour_headcount=0.0,
                ),
            ),
        }
        result = _solve(
            options,
            NetPlanConstraints(
                max_budget=1_000_000.0, max_equipment_units=7.0, max_labour_headcount=100.0
            ),
        )
        assert sum(a.equipment_units or 0.0 for a in result.selected_actions) <= 7.0

    def test_coverage_floor_binds_in_the_production_path(self) -> None:
        options = {
            "site-a": (
                _option("site-a", NetworkAction.EXIT, gm=800_000.0, cost=0.0, coverage_delta=-5.0),
                _option("site-a", NetworkAction.KEEP, gm=100_000.0, cost=0.0, coverage_delta=0.0),
            ),
        }
        result = _solve(
            options, NetPlanConstraints(max_budget=1_000_000.0, min_coverage_delta=0.0)
        )
        assert result.selected_actions[0].action is NetworkAction.KEEP

    def test_dilution_cap_binds_in_the_production_path(self) -> None:
        options = {
            "site-a": (
                _option("site-a", dilution_zone_id="hz-1"),
                _option("site-a", NetworkAction.KEEP, gm=10_000.0, cost=0.0),
            ),
            "site-b": (
                _option("site-b", dilution_zone_id="hz-1"),
                _option("site-b", NetworkAction.KEEP, gm=10_000.0, cost=0.0),
            ),
        }
        result = _solve(
            options, NetPlanConstraints(max_budget=1_000_000.0, max_open_per_dilution_zone=1)
        )
        assert len([a for a in result.selected_actions if a.action is NetworkAction.OPEN]) == 1


class TestTheProductionResultDeclaresWhatItTested:
    def test_a_capital_only_production_solve_declares_the_other_seven_absent(self) -> None:
        """The production result came back with both class tuples empty, so a
        plan from the runtime carried no statement about what it had been
        tested against at all."""
        options = {"site-a": (_option("site-a"),)}
        result = _solve(options, NetPlanConstraints(max_budget=1_000_000.0))
        assert result.modelled_constraint_classes == (ConstraintClass.CAPITAL,)
        assert ConstraintClass.SEQUENCING in result.unmodelled_constraint_classes

    def test_supplying_a_cap_moves_the_class_in_the_production_path_too(self) -> None:
        options = {"site-a": (_option("site-a", construction_days=1.0),)}
        result = _solve(
            options, NetPlanConstraints(max_budget=1_000_000.0, max_construction_days=10.0)
        )
        assert ConstraintClass.CONSTRUCTION in result.modelled_constraint_classes


class TestAnUndeclaredCostIsRefusedInProductionToo:
    def test_a_cap_with_an_undeclared_option_cost_is_refused(self) -> None:
        options = {
            "site-a": (_option("site-a", construction_days=40.0),),
            "site-b": (_option("site-b"),),
        }
        with pytest.raises(NetPlanProductionExecutionError) as excinfo:
            _solve(
                options, NetPlanConstraints(max_budget=1_000_000.0, max_construction_days=50.0)
            )
        # The reason has to be in the message, not only in __cause__: an operator
        # reading "OR-Tools NetPlan execution failed" goes to look at the solver,
        # when what happened is that an option declared no construction cost.
        assert "max_construction_days" in str(excinfo.value)
        assert "site-b" in str(excinfo.value)


class TestMixedDilutionMetadataIsRefused:
    """The second review finding.

    The original check refused only when *no* OPEN option declared a zone. With
    some declared and some not, the cap still bound -- on the ones that declared
    -- so the solve reported DILUTION as modelled while the undeclared openings
    were bound by nothing. That is worse than not constraining at all, because
    the result claims the constraint was applied.
    """

    def test_one_open_option_without_a_zone_is_refused(self) -> None:
        options = {
            "site-a": (_option("site-a", dilution_zone_id="hz-1"),),
            "site-b": (_option("site-b"),),  # OPEN, no zone
        }
        with pytest.raises(NetPlanProductionExecutionError) as excinfo:
            _solve(
                options, NetPlanConstraints(max_budget=1_000_000.0, max_open_per_dilution_zone=1)
            )
        message = str(excinfo.value)
        assert "dilution_zone_id" in message
        assert "site-b" in message

    def test_a_non_open_option_without_a_zone_is_fine(self) -> None:
        """Only openings land in a catchment; a KEEP or EXIT has nothing to
        dilute, so requiring a zone from it would be noise."""
        options = {
            "site-a": (_option("site-a", dilution_zone_id="hz-1"),),
            "site-b": (_option("site-b", NetworkAction.KEEP, gm=10_000.0, cost=0.0),),
        }
        result = _solve(
            options, NetPlanConstraints(max_budget=1_000_000.0, max_open_per_dilution_zone=1)
        )
        assert len(result.selected_actions) == 2


class TestMultiPeriodProductionCpSat:
    """Multi-period CP-SAT sequencing, state continuity, and resource caps."""

    @staticmethod
    def _solve_mp(options, constraints, *, planning_horizon: str = "2026-10-01..2027-03-31"):
        return _solve(options, constraints, planning_horizon=planning_horizon)

    @staticmethod
    def _mp_option(
        entity: str,
        action: NetworkAction,
        period_key: str,
        *,
        gm: float = 100_000.0,
        cost: float = 0.0,
        risk: float = 0.1,
        capacity_delta: int = 0,
        construction_days: float | None = 0.0,
        equipment_units: float | None = 0.0,
        labour_headcount: float | None = 0.0,
        coverage_delta: float | None = 0.0,
        dilution_zone_id: str = "",
        destination_site_id: str | None = None,
        notes: tuple[str, ...] = (),
    ) -> ActionOption:
        return ActionOption(
            entity_id=entity,
            action=action,
            expected_gross_margin=gm,
            budget_cost=cost,
            risk_score=risk,
            capacity_delta=capacity_delta,
            construction_days=construction_days,
            equipment_units=equipment_units,
            labour_headcount=labour_headcount,
            coverage_delta=coverage_delta,
            dilution_zone_id=dilution_zone_id,
            period_key=period_key,
            source_snapshot_ids=("snap-mp-2026q4",),
            destination_site_id=destination_site_id,
            notes=notes,
        )

    def test_two_period_feasible_plan_honours_cumulative_and_per_period_caps(self) -> None:
        options = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", gm=200_000.0, cost=0.0),
                self._mp_option(
                    "store-a", NetworkAction.IMPROVE, "2026Q4",
                    gm=280_000.0, cost=100_000.0,
                    construction_days=20.0, equipment_units=3.0, labour_headcount=4.0,
                ),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=200_000.0, cost=0.0),
                self._mp_option(
                    "store-a", NetworkAction.IMPROVE, "2027Q1",
                    gm=290_000.0, cost=100_000.0,
                    construction_days=20.0, equipment_units=3.0, labour_headcount=4.0,
                ),
            ),
            "site-b": (
                self._mp_option(
                    "site-b", NetworkAction.OPEN, "2026Q4",
                    gm=400_000.0, cost=150_000.0, capacity_delta=1,
                    construction_days=30.0, equipment_units=5.0, labour_headcount=6.0,
                    dilution_zone_id="hz-1",
                ),
                self._mp_option(
                    "site-b", NetworkAction.KEEP, "2026Q4",
                    gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
                self._mp_option(
                    "site-b", NetworkAction.KEEP, "2027Q1",
                    gm=180_000.0, cost=0.0, risk=0.1,
                ),
            ),
        }
        tight = NetPlanConstraints(
            max_budget=260_000.0,
            max_construction_days=60.0,
            max_equipment_units=9.0,
            max_labour_headcount=12.0,
            enforce_multiperiod_sequencing=True,
            max_budget_by_period={"2026Q4": 160_000.0, "2027Q1": 120_000.0},
            max_construction_days_by_period={"2026Q4": 35.0, "2027Q1": 25.0},
            max_equipment_units_by_period={"2026Q4": 5.0, "2027Q1": 4.0},
            max_labour_headcount_by_period={"2026Q4": 6.0, "2027Q1": 5.0},
        )
        res = self._solve_mp(options, tight)
        assert res.solver_status == STATUS_OPTIMAL
        assert ConstraintClass.SEQUENCING in res.modelled_constraint_classes
        assert ConstraintClass.SEQUENCING not in res.unmodelled_constraint_classes
        selected_map = {(a.entity_id, a.period_key): a.action for a in res.selected_actions}
        assert selected_map == {
            ("store-a", "2026Q4"): NetworkAction.KEEP,
            ("store-a", "2027Q1"): NetworkAction.IMPROVE,
            ("site-b", "2026Q4"): NetworkAction.OPEN,
            ("site-b", "2027Q1"): NetworkAction.KEEP,
        }
        assert validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=tight,
            solve_result=res,
            alternative_limit=None,
            expected_solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
        ) == ()

        # Counterfactual: raising 2026Q4 caps allows store-a IMPROVE in 2026Q4 alongside site-b OPEN.
        relaxed = NetPlanConstraints(
            max_budget=360_000.0,
            max_construction_days=80.0,
            max_equipment_units=12.0,
            max_labour_headcount=16.0,
            enforce_multiperiod_sequencing=True,
            max_budget_by_period={"2026Q4": 260_000.0, "2027Q1": 120_000.0},
            max_construction_days_by_period={"2026Q4": 55.0, "2027Q1": 25.0},
            max_equipment_units_by_period={"2026Q4": 8.0, "2027Q1": 4.0},
            max_labour_headcount_by_period={"2026Q4": 10.0, "2027Q1": 5.0},
        )
        res_relaxed = self._solve_mp(options, relaxed)
        selected_relaxed = {
            (a.entity_id, a.period_key): a.action for a in res_relaxed.selected_actions
        }
        assert selected_relaxed[("store-a", "2026Q4")] is NetworkAction.IMPROVE
        assert selected_relaxed[("site-b", "2026Q4")] is NetworkAction.OPEN

    def test_state_continuity_prevents_exit_then_operate_and_double_exit(self) -> None:
        # 1. Counterfactual: store-a loses -50k in Q4 vs 0 EXIT, but makes +500k in Q1.
        # Continuity forbids EXIT@2026Q4 + KEEP@2027Q1, forcing KEEP@2026Q4 + KEEP@2027Q1.
        recovering = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", gm=-50_000.0, risk=0.1),
                self._mp_option(
                    "store-a", NetworkAction.EXIT, "2026Q4",
                    gm=0.0, cost=10_000.0, risk=0.0, capacity_delta=-1,
                ),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=500_000.0, risk=0.1),
                self._mp_option(
                    "store-a", NetworkAction.EXIT, "2027Q1",
                    gm=0.0, cost=10_000.0, risk=0.0, capacity_delta=-1,
                ),
            ),
        }
        c = NetPlanConstraints(max_budget=500_000.0, enforce_multiperiod_sequencing=True)
        res_keep = self._solve_mp(recovering, c)
        assert res_keep.solver_status == STATUS_OPTIMAL
        assert [(a.period_key, a.action) for a in res_keep.selected_actions] == [
            ("2026Q4", NetworkAction.KEEP),
            ("2027Q1", NetworkAction.KEEP),
        ]

        # 2. Optimal exit in Q4: no Q1 action may be selected (no double-counting EXIT).
        chronic_loss = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", gm=-200_000.0, risk=0.2),
                self._mp_option(
                    "store-a", NetworkAction.EXIT, "2026Q4",
                    gm=0.0, cost=25_000.0, risk=0.05, capacity_delta=-1,
                ),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=-200_000.0, risk=0.2),
                self._mp_option(
                    "store-a", NetworkAction.EXIT, "2027Q1",
                    gm=0.0, cost=25_000.0, risk=0.05, capacity_delta=-1,
                ),
            ),
        }
        res_exit = self._solve_mp(chronic_loss, c)
        assert res_exit.solver_status == STATUS_OPTIMAL
        assert [(a.period_key, a.action) for a in res_exit.selected_actions] == [
            ("2026Q4", NetworkAction.EXIT),
        ]
        assert res_exit.budget_usage == 25_000.0
        assert res_exit.capacity_delta == -1
        assert res_exit.action_counts == {NetworkAction.EXIT: 1}
        assert validate_network_plan_solve_result(
            options_by_entity=chronic_loss,
            constraints=c,
            solve_result=res_exit,
            alternative_limit=None,
            expected_solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
        ) == ()

        # 3. Infeasible exit-then-operate: only EXIT in Q4, only KEEP in Q1, floor requires Q1 GM.
        exit_then_keep = {
            "store-a": (
                self._mp_option(
                    "store-a", NetworkAction.EXIT, "2026Q4",
                    gm=0.0, cost=10_000.0, risk=0.0, capacity_delta=-1,
                ),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=300_000.0, risk=0.1),
            ),
        }
        res_inf = self._solve_mp(
            exit_then_keep,
            NetPlanConstraints(
                max_budget=500_000.0,
                min_expected_gross_margin=100_000.0,
                enforce_multiperiod_sequencing=True,
            ),
        )
        assert res_inf.solver_status == STATUS_INFEASIBLE
        assert res_inf.infeasible is True
        assert any(
            d.violated_constraint == "min_expected_gross_margin" for d in res_inf.diagnostics
        )

    def test_candidate_lifecycle_and_cross_period_destination_exclusivity(self) -> None:
        # Candidate site cannot OPEN twice across periods, nor IMPROVE before OPEN.
        # Also store MOVE into site-b in 2026Q4 excludes site-b OPEN in 2027Q1.
        options = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", gm=100_000.0),
                self._mp_option(
                    "store-a", NetworkAction.MOVE, "2026Q4",
                    gm=300_000.0, cost=50_000.0, destination_site_id="site-b",
                ),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=100_000.0),
            ),
            "site-b": (
                self._mp_option(
                    "site-b", NetworkAction.KEEP, "2026Q4",
                    gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
                self._mp_option(
                    "site-b", NetworkAction.IMPROVE, "2026Q4",
                    gm=999_999.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
                self._mp_option(
                    "site-b", NetworkAction.OPEN, "2027Q1",
                    gm=250_000.0, cost=50_000.0, risk=0.1, capacity_delta=1,
                ),
                self._mp_option(
                    "site-b", NetworkAction.KEEP, "2027Q1",
                    gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
            ),
        }
        c = NetPlanConstraints(max_budget=500_000.0, enforce_multiperiod_sequencing=True)
        res = self._solve_mp(options, c)
        assert res.solver_status == STATUS_OPTIMAL
        selected_map = {(a.entity_id, a.period_key): a.action for a in res.selected_actions}
        assert selected_map[("site-b", "2026Q4")] is NetworkAction.KEEP
        assert not (
            selected_map[("store-a", "2026Q4")] is NetworkAction.MOVE
            and selected_map[("site-b", "2027Q1")] is NetworkAction.OPEN
        )

        # Candidate site cannot OPEN in both periods.
        double_open = {
            "site-c": (
                self._mp_option("site-c", NetworkAction.OPEN, "2026Q4", gm=200_000.0, cost=50_000.0),
                self._mp_option(
                    "site-c", NetworkAction.KEEP, "2026Q4",
                    gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
                self._mp_option("site-c", NetworkAction.OPEN, "2027Q1", gm=200_000.0, cost=50_000.0),
                self._mp_option(
                    "site-c", NetworkAction.KEEP, "2027Q1",
                    gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",),
                ),
            ),
        }
        res_single_open = self._solve_mp(double_open, c)
        assert sum(1 for a in res_single_open.selected_actions if a.action is NetworkAction.OPEN) == 1

    def test_cumulative_and_per_period_overage_infeasible_reveals_violated_constraints(self) -> None:
        options = {
            "store-a": (
                self._mp_option(
                    "store-a", NetworkAction.IMPROVE, "2026Q4",
                    gm=200_000.0, cost=150_000.0,
                    construction_days=30.0, equipment_units=5.0, labour_headcount=6.0,
                ),
                self._mp_option(
                    "store-a", NetworkAction.IMPROVE, "2027Q1",
                    gm=200_000.0, cost=150_000.0,
                    construction_days=30.0, equipment_units=5.0, labour_headcount=6.0,
                ),
            ),
        }
        # Cumulative budget / construction / equipment / labour overage
        res_cum = self._solve_mp(
            options,
            NetPlanConstraints(
                max_budget=250_000.0,
                max_construction_days=50.0,
                max_equipment_units=8.0,
                max_labour_headcount=10.0,
                enforce_multiperiod_sequencing=True,
            ),
        )
        assert res_cum.solver_status == STATUS_INFEASIBLE
        assert {d.violated_constraint for d in res_cum.diagnostics} >= {
            "max_budget",
            "max_construction_days",
            "max_equipment_units",
            "max_labour_headcount",
        }

        # Per-period cap overage in 2026Q4
        res_period = self._solve_mp(
            options,
            NetPlanConstraints(
                max_budget=500_000.0,
                max_budget_by_period={"2026Q4": 100_000.0},
                max_construction_days_by_period={"2026Q4": 20.0},
                max_equipment_units_by_period={"2026Q4": 4.0},
                max_labour_headcount_by_period={"2026Q4": 5.0},
            ),
        )
        assert res_period.solver_status == STATUS_INFEASIBLE
        assert {d.violated_constraint for d in res_period.diagnostics} >= {
            "max_budget_by_period.2026Q4",
            "max_construction_days_by_period.2026Q4",
            "max_equipment_units_by_period.2026Q4",
            "max_labour_headcount_by_period.2026Q4",
        }

    def test_multiperiod_alternatives_all_respect_continuity_and_caps(self) -> None:
        options = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", gm=100_000.0, cost=0.0),
                self._mp_option("store-a", NetworkAction.IMPROVE, "2026Q4", gm=180_000.0, cost=80_000.0),
                self._mp_option("store-a", NetworkAction.EXIT, "2026Q4", gm=0.0, cost=10_000.0, capacity_delta=-1),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", gm=110_000.0, cost=0.0),
                self._mp_option("store-a", NetworkAction.IMPROVE, "2027Q1", gm=190_000.0, cost=80_000.0),
            ),
            "site-b": (
                self._mp_option("site-b", NetworkAction.OPEN, "2026Q4", gm=200_000.0, cost=100_000.0, capacity_delta=1),
                self._mp_option("site-b", NetworkAction.KEEP, "2026Q4", gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",)),
                self._mp_option("site-b", NetworkAction.OPEN, "2027Q1", gm=190_000.0, cost=100_000.0, capacity_delta=1),
                self._mp_option("site-b", NetworkAction.KEEP, "2027Q1", gm=0.0, cost=0.0, risk=0.0, notes=("defer_candidate_site",)),
            ),
        }
        c = NetPlanConstraints(max_budget=250_000.0, enforce_multiperiod_sequencing=True)
        res = self._solve_mp(options, c)
        assert res.solver_status == STATUS_OPTIMAL
        assert len(res.alternatives) >= 2
        assert validate_network_plan_solve_result(
            options_by_entity=options,
            constraints=c,
            solve_result=res,
            alternative_limit=None,
            expected_solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
        ) == ()
        for candidate_actions in (
            res.selected_actions,
            *(alt.actions for alt in res.alternatives),
        ):
            site_actions = sorted(
                (a for a in candidate_actions if a.entity_id == "site-b"),
                key=lambda a: a.period_key,
            )
            open_idx = next(
                (i for i, a in enumerate(site_actions) if a.action is NetworkAction.OPEN),
                None,
            )
            if open_idx is not None:
                assert all(
                    "defer_candidate_site" not in a.notes
                    for a in site_actions[open_idx + 1 :]
                )
        for alt in res.alternatives:
            store_actions = [a for a in alt.actions if a.entity_id == "store-a"]
            if any(a.action is NetworkAction.EXIT and a.period_key == "2026Q4" for a in store_actions):
                assert len(store_actions) == 1

    def test_multiperiod_input_validation_fails_closed_as_input_error(self) -> None:
        # 1. Mixed blank and non-blank period_key
        mixed = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4"),
                self._mp_option("store-a", NetworkAction.IMPROVE, ""),
            ),
        }
        with pytest.raises(NetPlanProductionInputError, match="period_key"):
            self._solve_mp(mixed, NetPlanConstraints(max_budget=500_000.0))

        # 2. Duplicate (entity_id, period_key, action)
        dup = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4"),
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4"),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1"),
            ),
        }
        with pytest.raises(NetPlanProductionInputError, match="duplicate"):
            self._solve_mp(dup, NetPlanConstraints(max_budget=500_000.0))

        # 3. enforce_multiperiod_sequencing with < 2 periods
        one_period = {
            "store-a": (self._mp_option("store-a", NetworkAction.KEEP, "2026Q4"),),
        }
        with pytest.raises(NetPlanProductionInputError, match="enforce_multiperiod_sequencing"):
            self._solve_mp(one_period, NetPlanConstraints(max_budget=500_000.0, enforce_multiperiod_sequencing=True))

        # 4. Unknown period_key in per-period cap
        two_period = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4"),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1"),
            ),
        }
        with pytest.raises(NetPlanProductionInputError, match="2028Q1"):
            self._solve_mp(two_period, NetPlanConstraints(max_budget=500_000.0, max_budget_by_period={"2028Q1": 100.0}))

        # 5. Undeclared resource cost in capped period
        undeclared = {
            "store-a": (
                self._mp_option("store-a", NetworkAction.KEEP, "2026Q4", construction_days=None),
                self._mp_option("store-a", NetworkAction.KEEP, "2027Q1", construction_days=5.0),
            ),
        }
        with pytest.raises(NetPlanProductionInputError, match="max_construction_days_by_period"):
            self._solve_mp(
                undeclared,
                NetPlanConstraints(
                    max_budget=500_000.0,
                    max_construction_days_by_period={"2026Q4": 10.0},
                ),
            )

        # 6. Calendar period_key outside planning_horizon even with lease disabled
        with pytest.raises(NetPlanProductionInputError, match="outside planning_horizon"):
            self._solve_mp(
                two_period,
                NetPlanConstraints(max_budget=500_000.0, enforce_multiperiod_sequencing=True),
                planning_horizon="2026Q4",
            )


def test_http_422_maps_lease_blocked_undeclared_resource_and_reserved_period_delimiter(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.netplan import create_netplan_router
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurableNetPlanRepository

    for key in ("ODP_REQUIRE_LIVE_DATA", "ODP_DEPLOY_ENV", "ODAY_ENV", "ODP_ENV", "APP_ENV"):
        monkeypatch.delenv(key, raising=False)

    class _OwnerDouble:
        def __init__(self, repo: DurableNetPlanRepository) -> None:
            self.repo = repo

        def permission(self, _action: Any):
            return lambda: None

        @contextmanager
        def operation(self, _request: Request, _action: Any, _body: Any = None):
            yield SimpleNamespace(repository=self.repo, outcome_registry=lambda: None)

    engine = SqliteEngine(tmp_path / "netplan-route-422.sqlite")
    try:
        repository = DurableNetPlanRepository(SqliteDocumentStore(engine))
        app = FastAPI()

        @app.middleware("http")
        async def correlation(request: Request, call_next):
            request.state.correlation_id = request.headers.get("X-Correlation-Id", "corr-http-422")
            return await call_next(request)

        app.include_router(
            create_netplan_router(
                repository=repository,
                runtime_mode="production",
                production_executor=NetPlanProductionExecutor(),
                request_owner=_OwnerDouble(repository),
            )
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            created = client.post(
                "/netplan/scenarios",
                json={
                    "tenant_id": "tenant-http-422",
                    "scenario_name": "lease-blocked-missing-labour",
                    "planning_horizon": "2026Q4",
                    "constraints": {
                        "max_budget": 100.0,
                        "enforce_lease_admissibility": True,
                        "max_labour_headcount": 1.0,
                    },
                    "existing_stores": [
                        {
                            "store_id": "A",
                            "period_key": "2026Q4",
                            "baseline_gross_margin": 100.0,
                            "source_snapshot_ids": ["sim"],
                        }
                    ],
                },
            )
            assert created.status_code == 201, created.text
            scenario_id = created.json()["scenario_id"]

            solved = client.post(
                f"/netplan/scenarios/{scenario_id}/solve",
                json={"actor": "planner", "alternative_limit": 2},
            )
            assert solved.status_code == 422, solved.text
            assert "max_labour_headcount" in solved.json()["detail"]
            assert repository.get_solve(scenario_id) is None
            saved = repository.get_scenario(scenario_id)
            assert saved is not None
            assert saved.status is NetPlanScenarioStatus.DRAFT

            bad_period = client.post(
                "/netplan/scenarios",
                json={
                    "tenant_id": "tenant-http-422",
                    "scenario_name": "reserved-delimiter",
                    "planning_horizon": "2026-10-01..2027-03-31",
                    "constraints": {"max_budget": 100.0},
                    "existing_stores": [
                        {
                            "store_id": "A",
                            "period_key": "P@Q",
                            "baseline_gross_margin": 100.0,
                            "source_snapshot_ids": ["sim-a"],
                        },
                        {
                            "store_id": "A@P",
                            "period_key": "Q",
                            "baseline_gross_margin": 100.0,
                            "source_snapshot_ids": ["sim-b"],
                        },
                    ],
                },
            )
            assert bad_period.status_code == 422, bad_period.text
            assert "reserved delimiter '@'" in bad_period.json()["detail"]
    finally:
        engine.close()
