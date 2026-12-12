from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from models.shared_ml.oss_capabilities import OssCapabilityUnavailable
from modules.netplan.domain.planning import NetPlanScenario
from solver.evolutionary.pareto import (
    EvolutionaryPortfolioOption,
    EvolutionaryPortfolioResult,
    solve_portfolio_frontier,
)
from solver.netplan import (
    STATUS_FEASIBLE,
    STATUS_INFEASIBLE,
    STATUS_OPTIMAL,
    ActionOption,
    NetworkAction,
    NetworkPlanCandidate,
    NetworkPlanSolveResult,
)
from solver.netplan.optimizer import (
    _candidate_from_selected,
    _destination_site_option_groups,
    _effective_budget_cost,
    _option_is_lease_admissible,
    _require_declared_resource,
    _require_lease_admissibility,
    _require_open_options_declare_zone,
    diagnose_infeasible,
)
from solver.netplan.robust import (
    STATUS_FAILED as ROBUST_FAILED,
)
from solver.netplan.robust import (
    STATUS_FEASIBLE as ROBUST_FEASIBLE,
)
from solver.netplan.robust import (
    STATUS_INFEASIBLE as ROBUST_INFEASIBLE,
)
from solver.netplan.robust import (
    STATUS_OPTIMAL as ROBUST_OPTIMAL,
)
from solver.netplan.robust import (
    STATUS_SOLVER_UNAVAILABLE,
    STATUS_UNBOUNDED,
    RobustNetPlanConstraints,
    RobustObjective,
    Scenario,
    ScenarioActionOption,
    solve_robust_network_plan,
)


class NetPlanProductionExecutionError(RuntimeError):
    """Raised when the production OSS solver contract cannot complete."""


class NetPlanProductionInputError(NetPlanProductionExecutionError, ValueError):
    """The scenario is not an input the production contract accepts.

    Missing source lineage, an option that does not declare the resource a cap
    counts, an unevaluated lease, an opening in no catchment: the caller has to
    change the scenario, and nothing about the solver runtime is wrong. It is a
    ``ValueError`` so every caller that already reports input rejection (HTTP
    422) does so for these too, and a ``NetPlanProductionExecutionError`` so
    code that catches the production contract's failures still catches it.
    """


class NetPlanSolverUnavailableError(NetPlanProductionExecutionError):
    """A solver runtime or library the production contract needs is missing."""

    code = "NETPLAN_SOLVER_UNAVAILABLE"


def require_production_source_lineage(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> list[str]:
    """Return the scenario's source snapshot ids, refusing options without any.

    The one lineage rule for production NetPlan: scenario creation applies it
    before persisting and the executor applies it again before solving.
    """
    return _require_source_lineage([
        (option.entity_id, option.source_snapshot_ids)
        for options in options_by_entity.values()
        for option in options
    ])


def _require_source_lineage(lineage: Sequence[tuple[str, Any]]) -> list[str]:
    # Check raw IDs before domain mapping can turn None into "None". The
    # same rule also guards persisted/directly constructed solve options.
    source_snapshot_ids: set[str] = set()
    missing_lineage: set[str] = set()
    for entity_id, snapshot_ids in lineage:
        if (
            isinstance(snapshot_ids, (list, tuple))
            and snapshot_ids
            and all(isinstance(value, str) and value.strip() for value in snapshot_ids)
        ):
            source_snapshot_ids.update(snapshot_ids)
        else:
            missing_lineage.add(entity_id)
    if not source_snapshot_ids:
        raise NetPlanProductionInputError(
            "production NetPlan requires source snapshot lineage"
        )
    if missing_lineage:
        raise NetPlanProductionInputError(
            "production NetPlan options are missing source lineage: "
            + ", ".join(sorted(missing_lineage))
        )
    return sorted(source_snapshot_ids)


def require_production_input_lineage(
    *,
    existing_stores: Sequence[Any] | None,
    candidate_sites: Sequence[Any] | None,
    allow_empty: bool = False,
) -> None:
    """Apply the production lineage rule to scenario inputs before they are saved.

    An option's lineage is its entity input's ``source_snapshot_ids``; lease
    evaluation only appends evidence snapshots to it. Inspect these IDs before
    domain mapping coerces them to strings. ``allow_empty`` is for partial
    updates that replace no entity options, including area-draft handovers.
    """
    lineage = [
        (
            str(raw[id_field]) if isinstance(raw, Mapping) else getattr(raw, id_field),
            raw.get("source_snapshot_ids") if isinstance(raw, Mapping)
            else raw.source_snapshot_ids,
        )
        for inputs, id_field in (
            (existing_stores or (), "store_id"),
            (candidate_sites or (), "candidate_site_id"),
        )
        for raw in inputs
    ]
    if allow_empty and not lineage:
        return
    _require_source_lineage(lineage)


NETPLAN_PRODUCTION_SOLVER_VERSION = "netplan-ortools-cp-sat-v2"


@dataclass(frozen=True)
class NetPlanProductionExecution:
    result: NetworkPlanSolveResult
    metadata: dict[str, Any]


class NetPlanProductionExecutor:
    """Run OR-Tools, CVXPY, and NSGA-II against one live scenario."""

    def execute(
        self,
        scenario: NetPlanScenario,
        *,
        alternative_limit: int,
    ) -> NetPlanProductionExecution:
        if alternative_limit < 0:
            raise ValueError("alternative_limit must be non-negative")
        source_snapshot_ids = require_production_source_lineage(scenario.options_by_entity)

        try:
            primary = _solve_ortools_cp_sat(scenario)
        except NetPlanProductionExecutionError:
            raise
        except ValueError as exc:
            # An input the model refuses -- an option with no declared
            # construction cost, an opening in no catchment -- is a rejection,
            # not a solver failure. Carry the cause's message: ODP-FR-NET-004
            # requires the reason for an unusable result to be reported, and a
            # reason reachable only through __cause__ is not reported.
            raise NetPlanProductionInputError(f"NetPlan input rejected: {exc}") from exc
        except Exception as exc:
            raise NetPlanProductionExecutionError(
                f"OR-Tools NetPlan execution failed: {exc}"
            ) from exc
        if primary.solver_status not in {
            STATUS_OPTIMAL,
            STATUS_FEASIBLE,
            STATUS_INFEASIBLE,
        }:
            raise NetPlanSolverUnavailableError(
                f"OR-Tools returned unsupported status {primary.solver_status!r}"
            )

        if primary.solver_status in {STATUS_OPTIMAL, STATUS_FEASIBLE} and alternative_limit:
            alternatives = _solve_cp_sat_alternatives(
                scenario,
                primary=primary,
                alternative_limit=alternative_limit,
            )
            primary = replace(primary, alternatives=alternatives)

        robust = _run_robust_contract(scenario)
        if robust.solver_status in {
            STATUS_SOLVER_UNAVAILABLE,
            ROBUST_FAILED,
            STATUS_UNBOUNDED,
        }:
            message = "CVXPY robust NetPlan failed closed: " + "; ".join(
                item.message for item in robust.diagnostics
            )
            if robust.solver_status == STATUS_SOLVER_UNAVAILABLE:
                raise NetPlanSolverUnavailableError(message)
            if (
                robust.solver_status == ROBUST_FAILED
                and robust.diagnostics
                and all(item.code == "INVALID_INPUT" for item in robust.diagnostics)
            ):
                raise NetPlanProductionInputError(message)
            raise NetPlanProductionExecutionError(message)
        if robust.solver_status not in {ROBUST_OPTIMAL, ROBUST_FEASIBLE, ROBUST_INFEASIBLE}:
            raise NetPlanSolverUnavailableError(
                f"CVXPY robust NetPlan returned unsupported status {robust.solver_status!r}"
            )

        admissible_frontier_options = tuple(
            EvolutionaryPortfolioOption(
                option_id=f"{option.entity_id}:{option.action.value}",
                expected_gross_margin=option.expected_gross_margin,
                budget_cost=_effective_budget_cost(option, scenario.constraints),
                risk_score=option.risk_score,
            )
            for entity_id in sorted(scenario.options_by_entity)
            for option in scenario.options_by_entity[entity_id]
            if _option_is_lease_admissible(option, scenario.constraints)
        )
        has_entity_without_admissible = scenario.constraints.lease_constraint_active and any(
            not any(
                _option_is_lease_admissible(option, scenario.constraints)
                for option in options
            )
            for options in scenario.options_by_entity.values()
        )
        if not admissible_frontier_options or has_entity_without_admissible:
            frontier = EvolutionaryPortfolioResult(
                status="infeasible",
                candidates=(),
                population_size=80,
                generations=80,
                seed=42,
            )
        else:
            try:
                frontier = solve_portfolio_frontier(
                    options=admissible_frontier_options,
                    max_budget=scenario.constraints.max_budget,
                    min_selected=len(scenario.options_by_entity),
                    max_selected=len(scenario.options_by_entity),
                )
            except (ImportError, OssCapabilityUnavailable) as exc:
                raise NetPlanSolverUnavailableError(
                    "pymoo NSGA-II runtime is unavailable"
                ) from exc
            except ValueError as exc:
                raise NetPlanProductionInputError(f"NetPlan input rejected: {exc}") from exc
            except Exception as exc:
                raise NetPlanProductionExecutionError(
                    "pymoo NSGA-II NetPlan frontier failed to execute"
                ) from exc
        if frontier.status not in {"optimal_frontier", "infeasible"}:
            raise NetPlanSolverUnavailableError(
                f"pymoo NSGA-II returned unsupported status {frontier.status!r}"
            )

        lease_metadata = _build_lease_provenance_metadata(scenario)
        try:
            library_versions = {library: version(library) for library in ("ortools", "cvxpy", "pymoo")}
        except PackageNotFoundError as exc:
            raise NetPlanSolverUnavailableError(
                "NetPlan solver library metadata is unavailable"
            ) from exc

        metadata = {
            "mode": "production_oss",
            "model_version": scenario.model_version,
            "feature_version": scenario.feature_version,
            "policy_version": scenario.constraints.policy_version,
            "source_snapshot_ids": source_snapshot_ids,
            **({"lease_admissibility": lease_metadata} if lease_metadata is not None else {}),
            "engines": {
                "authoritative": {
                    "library": "ortools",
                    "library_version": library_versions["ortools"],
                    "solver": "CP-SAT",
                    "contract_version": primary.solver_version,
                    "status": primary.solver_status,
                },
                "robust": {
                    "library": "cvxpy",
                    "library_version": library_versions["cvxpy"],
                    "solver": robust.solver_name,
                    "contract_version": robust.solver_version,
                    "status": robust.solver_status,
                    "objective": robust.objective_type.value,
                    "scenario_values": dict(robust.scenario_values),
                    "selected_action_ids": [
                        option.option_id for option in robust.selected_actions
                    ],
                    "stable_action_ids": list(robust.stable_action_ids),
                },
                "frontier": {
                    "library": "pymoo",
                    "library_version": library_versions["pymoo"],
                    "solver": frontier.engine,
                    "status": frontier.status,
                    "population_size": frontier.population_size,
                    "generations": frontier.generations,
                    "seed": frontier.seed,
                    "candidate_count": len(frontier.candidates),
                    "candidates": [
                        {
                            "option_ids": list(candidate.option_ids),
                            "expected_gross_margin": candidate.expected_gross_margin,
                            "budget_cost": candidate.budget_cost,
                            "average_risk": candidate.average_risk,
                        }
                        for candidate in frontier.candidates[:alternative_limit]
                    ],
                },
            },
        }
        return NetPlanProductionExecution(result=primary, metadata=metadata)


def _solve_cp_sat_alternatives(
    scenario: NetPlanScenario,
    *,
    primary: NetworkPlanSolveResult,
    alternative_limit: int,
) -> tuple[NetworkPlanCandidate, ...]:
    """Enumerate distinct feasible CP-SAT plans without exhaustive search.

    The library solver has an exhaustive candidate ranking contract, but the
    production path must keep its alternatives in the CP-SAT execution path.
    Re-solving with a no-good constraint for each selected action signature
    keeps the alternatives feasible and avoids calling the library solver to
    manufacture production evidence.
    """
    excluded = {_selected_action_signature(primary.selected_actions)}
    alternatives: list[NetworkPlanCandidate] = []
    for _ in range(alternative_limit):
        candidate_result = _solve_ortools_cp_sat(
            scenario,
            excluded_signatures=excluded,
        )
        if candidate_result.solver_status not in {STATUS_OPTIMAL, STATUS_FEASIBLE}:
            break
        candidate = _candidate_from_selected(
            sorted(candidate_result.selected_actions, key=lambda action: action.entity_id),
            scenario.constraints,
            100_000.0,
        )
        if candidate.action_signature in excluded:
            break
        alternatives.append(candidate)
        excluded.add(candidate.action_signature)
    return tuple(alternatives)


def _selected_action_signature(
    selected_actions: tuple[ActionOption, ...],
) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((action.entity_id, action.action.value) for action in selected_actions)
    )


def _solve_ortools_cp_sat(
    scenario: NetPlanScenario,
    *,
    excluded_signatures: set[tuple[tuple[str, str], ...]] | None = None,
) -> NetworkPlanSolveResult:
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        raise NetPlanSolverUnavailableError("OR-Tools CP-SAT runtime is unavailable") from exc
    if not scenario.options_by_entity or any(
        not options for options in scenario.options_by_entity.values()
    ):
        return _infeasible_primary(scenario)
    if scenario.constraints.lease_constraint_active:
        _require_lease_admissibility(scenario.options_by_entity)

    money_scale = 100
    risk_scale = 1_000_000
    model = cp_model.CpModel()
    variables = {
        (entity_id, index): model.new_bool_var(f"action_{entity_id}_{index}")
        for entity_id, options in scenario.options_by_entity.items()
        for index, _option in enumerate(options)
    }
    for entity_id, options in scenario.options_by_entity.items():
        model.add(sum(variables[(entity_id, index)] for index in range(len(options))) == 1)
    if scenario.constraints.lease_constraint_active:
        for entity_id, options in scenario.options_by_entity.items():
            for index, option in enumerate(options):
                if not _option_is_lease_admissible(option, scenario.constraints):
                    model.add(variables[(entity_id, index)] == 0)
    for _site_id, members in _destination_site_option_groups(
        scenario.options_by_entity
    ).items():
        model.add(sum(variables[(entity_id, index)] for entity_id, index in members) <= 1)
    for signature in excluded_signatures or set():
        selected_variables = [
            variables[(entity_id, index)]
            for entity_id, action in signature
            for index, option in enumerate(scenario.options_by_entity[entity_id])
            if option.action.value == action
        ]
        if len(selected_variables) == len(scenario.options_by_entity):
            model.add(sum(selected_variables) <= len(scenario.options_by_entity) - 1)
    model.add(
        sum(
            variables[(entity_id, index)]
            * round(_effective_budget_cost(option, scenario.constraints) * money_scale)
            for entity_id, options in scenario.options_by_entity.items()
            for index, option in enumerate(options)
        )
        <= round(scenario.constraints.max_budget * money_scale)
    )
    if scenario.constraints.min_expected_gross_margin is not None:
        model.add(
            sum(
                variables[(entity_id, index)] * round(option.expected_gross_margin * money_scale)
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
            )
            >= round(scenario.constraints.min_expected_gross_margin * money_scale)
        )
    if scenario.constraints.min_capacity_delta is not None:
        model.add(
            sum(
                variables[(entity_id, index)] * option.capacity_delta
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
            )
            >= scenario.constraints.min_capacity_delta
        )
    entity_count = len(scenario.options_by_entity)
    if scenario.constraints.max_average_risk is not None:
        model.add(
            sum(
                variables[(entity_id, index)] * round(option.risk_score * risk_scale)
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
            )
            <= round(scenario.constraints.max_average_risk * entity_count * risk_scale)
        )
    for action, minimum in scenario.constraints.min_action_counts.items():
        model.add(
            sum(
                variables[(entity_id, index)]
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
                if option.action is action
            )
            >= minimum
        )
    for action, maximum in scenario.constraints.max_action_counts.items():
        model.add(
            sum(
                variables[(entity_id, index)]
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
                if option.action is action
            )
            <= maximum
        )

    # ODP-FR-NET-002 in the production solver.
    #
    # These duplicate `solver/netplan/optimizer.py`, which is the shape that let
    # the gap open: the pywraplp model there and this CP-SAT model are two
    # implementations of one requirement, and a constraint added to one is
    # simply absent from the other. NetPlanService routes production solves
    # through here, so constraints that exist only in the other file are
    # constraints production does not have.
    for attribute, cap, label in (
        ("construction_days", scenario.constraints.max_construction_days, "max_construction_days"),
        ("equipment_units", scenario.constraints.max_equipment_units, "max_equipment_units"),
        ("labour_headcount", scenario.constraints.max_labour_headcount, "max_labour_headcount"),
    ):
        if cap is None:
            continue
        _require_declared_resource(scenario.options_by_entity, attribute, label)
        model.add(
            sum(
                variables[(entity_id, index)]
                * round(float(getattr(option, attribute)) * money_scale)
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
            )
            <= round(cap * money_scale)
        )

    if scenario.constraints.min_coverage_delta is not None:
        _require_declared_resource(
            scenario.options_by_entity, "coverage_delta", "min_coverage_delta"
        )
        model.add(
            sum(
                variables[(entity_id, index)]
                * round(float(option.coverage_delta) * money_scale)
                for entity_id, options in scenario.options_by_entity.items()
                for index, option in enumerate(options)
            )
            >= round(scenario.constraints.min_coverage_delta * money_scale)
        )

    if scenario.constraints.max_open_per_dilution_zone is not None:
        _require_open_options_declare_zone(scenario.options_by_entity)
        zones = {
            option.dilution_zone_id
            for options in scenario.options_by_entity.values()
            for option in options
            if option.action is NetworkAction.OPEN
        }
        for zone in sorted(zones):
            model.add(
                sum(
                    variables[(entity_id, index)]
                    for entity_id, options in scenario.options_by_entity.items()
                    for index, option in enumerate(options)
                    if option.action is NetworkAction.OPEN
                    and option.dilution_zone_id == zone
                )
                <= scenario.constraints.max_open_per_dilution_zone
            )
    model.maximize(
        sum(
            variables[(entity_id, index)]
            * (
                round(option.expected_gross_margin * money_scale)
                - round(option.risk_score * 100_000 * money_scale / entity_count)
            )
            for entity_id, options in scenario.options_by_entity.items()
            for index, option in enumerate(options)
        )
    )
    solver = cp_model.CpSolver()
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE:
        return _infeasible_primary(scenario)
    if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
        raise NetPlanSolverUnavailableError(
            f"OR-Tools CP-SAT returned unsupported status {status!r}"
        )
    selected = tuple(
        option
        for entity_id, options in scenario.options_by_entity.items()
        for index, option in enumerate(options)
        if solver.value(variables[(entity_id, index)])
    )
    expected = round(sum(option.expected_gross_margin for option in selected), 4)
    budget = round(
        sum(_effective_budget_cost(option, scenario.constraints) for option in selected),
        4,
    )
    average_risk = round(
        sum(option.risk_score for option in selected) / len(selected),
        4,
    )
    capacity = sum(option.capacity_delta for option in selected)
    counts = dict(Counter(option.action for option in selected))
    bindings: list[str] = []
    if abs(budget - scenario.constraints.max_budget) <= 0.01:
        bindings.append("max_budget")
    if (
        scenario.constraints.min_expected_gross_margin is not None
        and abs(expected - scenario.constraints.min_expected_gross_margin) <= 0.01
    ):
        bindings.append("min_expected_gross_margin")
    return NetworkPlanSolveResult(
        modelled_constraint_classes=scenario.constraints.modelled_classes(),
        unmodelled_constraint_classes=scenario.constraints.unmodelled_classes(),
        solver_status=(STATUS_OPTIMAL if status == cp_model.OPTIMAL else STATUS_FEASIBLE),
        objective_value=round(float(solver.objective_value) / money_scale, 4),
        selected_actions=selected,
        expected_gross_margin=expected,
        budget_usage=budget,
        average_risk=average_risk,
        capacity_delta=capacity,
        action_counts=counts,
        binding_constraints=tuple(bindings),
        solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
    )


def _infeasible_primary(scenario: NetPlanScenario) -> NetworkPlanSolveResult:
    return NetworkPlanSolveResult(
        modelled_constraint_classes=scenario.constraints.modelled_classes(),
        unmodelled_constraint_classes=scenario.constraints.unmodelled_classes(),
        solver_status=STATUS_INFEASIBLE,
        objective_value=0.0,
        selected_actions=(),
        expected_gross_margin=0.0,
        budget_usage=0.0,
        average_risk=0.0,
        capacity_delta=0,
        action_counts={},
        binding_constraints=(),
        infeasible=True,
        diagnostics=tuple(
            diagnose_infeasible(
                scenario.options_by_entity,
                scenario.constraints,
            )
        ),
        solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
    )


def _run_robust_contract(scenario: NetPlanScenario) -> Any:
    scenarios = (
        Scenario("downside", 0.25),
        Scenario("expected", 0.5),
        Scenario("upside", 0.25),
    )
    options = {
        entity_id: tuple(
            ScenarioActionOption(
                option_id=f"{option.entity_id}:{option.action.value}",
                entity_id=option.entity_id,
                action=option.action,
                scenario_values={
                    "downside": max(
                        0.0,
                        option.expected_gross_margin * (1.0 - option.risk_score),
                    ),
                    "expected": option.expected_gross_margin,
                    "upside": option.expected_gross_margin
                    * (1.0 + (1.0 - option.risk_score) * 0.1),
                },
                budget_cost=_effective_budget_cost(option, scenario.constraints),
                risk_score=option.risk_score,
                capacity_delta=option.capacity_delta,
                admissible=_option_is_lease_admissible(option, scenario.constraints),
                destination_site_id=option.destination_site_id,
            )
            for option in entity_options
        )
        for entity_id, entity_options in scenario.options_by_entity.items()
    }
    minimums = (
        {"expected": scenario.constraints.min_expected_gross_margin}
        if scenario.constraints.min_expected_gross_margin is not None
        else {}
    )
    return solve_robust_network_plan(
        options_by_entity=options,
        scenarios=scenarios,
        constraints=RobustNetPlanConstraints(
            max_budget=scenario.constraints.max_budget,
            min_value_by_scenario=minimums,
            min_capacity_delta=scenario.constraints.min_capacity_delta,
            max_average_risk=scenario.constraints.max_average_risk,
            min_action_counts=scenario.constraints.min_action_counts,
            max_action_counts=scenario.constraints.max_action_counts,
        ),
        objective=RobustObjective.CVAR,
        downside_weight=0.5,
    )


_NO_LEASE_RECORD_EVIDENCE = frozenset(
    {
        "missing-store-lease-contract",
        "missing-candidate-lease-terms",
        "missing-source",
        "missing-dest",
        "no-lease-commitment-defer",
    }
)

LEASE_SIMULATED_VALIDATION_NOTICE = (
    "Validated on SIMULATED pilot lease data only; not real-data or live validation."
)


def _build_lease_provenance_metadata(scenario: NetPlanScenario) -> dict[str, Any] | None:
    """Lease data provenance for a lease-constrained solve.

    Shared by the MIP service path and the CP-SAT production executor so both
    record the same disclosure, and read by the Operator projection so the
    console shows it next to every plan row.
    """
    if not scenario.constraints.lease_constraint_active:
        return None
    lease_results = [
        option.lease_admissibility
        for options in scenario.options_by_entity.values()
        for option in options
        if option.lease_admissibility is not None
    ]
    simulated = any(result.is_simulated for result in lease_results)
    snapshot_ids = sorted({result.evidence_snapshot_id for result in lease_results})
    record_backed = any(
        part.strip() not in _NO_LEASE_RECORD_EVIDENCE
        for result in lease_results
        for part in result.evidence_snapshot_id.split("+")
        if part.strip()
    )
    if simulated:
        provenance = "SIMULATED_ONLY"
        notice = LEASE_SIMULATED_VALIDATION_NOTICE
    elif not record_backed:
        provenance = "NO_LEASE_RECORDS"
        notice = (
            "No lease records were found for this scenario; every lease-dependent "
            "action was refused fail-closed."
        )
    else:
        provenance = "AUTHORITATIVE"
        notice = "Evaluated against non-simulated lease contract records."
    return {
        "enforced": True,
        "max_lease_overlap_days": scenario.constraints.max_lease_overlap_days,
        "simulated_data_only": simulated,
        "data_provenance": provenance,
        "validation_notice": notice,
        "evidence_snapshot_ids": snapshot_ids,
    }


__all__ = [
    "LEASE_SIMULATED_VALIDATION_NOTICE",
    "NetPlanProductionExecution",
    "NetPlanProductionExecutionError",
    "NetPlanProductionExecutor",
    "NetPlanProductionInputError",
    "NetPlanSolverUnavailableError",
    "require_production_input_lineage",
    "require_production_source_lineage",
]
