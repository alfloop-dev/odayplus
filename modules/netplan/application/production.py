from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from models.shared_ml.oss_capabilities import OssCapabilityUnavailable
from modules.netplan.domain.planning import (
    NetPlanScenario,
    validate_periods_within_planning_horizon,
)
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
    _action_signature_for_actions,
    _candidate_from_selected,
    _candidate_rank_key,
    _canonical_options_by_entity,
    _decimal_value,
    _decision_slot_count,
    _destination_site_option_groups,
    _effective_budget_cost,
    _entity_period_groups,
    _entity_reachable_sites,
    _global_ordered_periods,
    _is_candidate_defer_option,
    _is_candidate_entity_options,
    _is_multiperiod_domain,
    _lease_source_site_id,
    _normalized_period_key,
    _occupied_destination_site_id,
    _option_is_lease_admissible,
    _ordered_periods,
    _period_sort_key,
    _require_declared_constraint_inputs,
    _require_declared_resource,
    _require_open_options_declare_zone,
    _requires_prior_open_for_candidate,
    _scaled_integer_values,
    _scaled_integer_values_decimal,
    _selected_action_count_bounds,
    _validate_option_domain,
    compute_solver_problem_hash,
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


NETPLAN_PRODUCTION_SOLVER_VERSION = "netplan-ortools-cp-sat-v3"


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

        is_multiperiod = _is_multiperiod_domain(scenario.options_by_entity)
        slot_count = _decision_slot_count(scenario.options_by_entity)
        ordered_periods = _ordered_periods(scenario.options_by_entity)
        option_ids = _production_option_id_map(
            scenario.options_by_entity,
            is_multiperiod=is_multiperiod,
        )
        admissible_frontier_options = tuple(
            EvolutionaryPortfolioOption(
                option_id=option_ids[(entity_id, index)],
                expected_gross_margin=option.expected_gross_margin,
                budget_cost=_effective_budget_cost(option, scenario.constraints),
                risk_score=option.risk_score,
            )
            for entity_id in sorted(scenario.options_by_entity)
            for index, option in enumerate(scenario.options_by_entity[entity_id])
            if _option_is_lease_admissible(option, scenario.constraints)
        )
        has_entity_without_admissible = scenario.constraints.lease_constraint_active and any(
            not any(
                _option_is_lease_admissible(option, scenario.constraints)
                for option in options
            )
            for options in scenario.options_by_entity.values()
        )
        min_frontier_selected = len(scenario.options_by_entity)
        if (
            not admissible_frontier_options
            or has_entity_without_admissible
            or len(admissible_frontier_options) < min_frontier_selected
        ):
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
                    min_selected=min_frontier_selected,
                    max_selected=min(slot_count, len(admissible_frontier_options)),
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

        problem_hash = compute_solver_problem_hash(
            scenario.options_by_entity,
            scenario.constraints,
            100_000.0,
            alternative_limit,
            scenario.model_version,
        )
        metadata = {
            "mode": "production_oss",
            "model_version": scenario.model_version,
            "feature_version": scenario.feature_version,
            "policy_version": scenario.constraints.policy_version,
            "problem_hash": problem_hash,
            "source_snapshot_ids": source_snapshot_ids,
            **({"periods": list(ordered_periods)} if ordered_periods else {}),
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


def _duplicate_action_option_keys(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> set[tuple[str, str, NetworkAction]]:
    counts = Counter(
        (option.entity_id, _normalized_period_key(option.period_key), option.action)
        for options in options_by_entity.values()
        for option in options
    )
    return {key for key, count in counts.items() if count > 1}


def _production_option_id(
    option: ActionOption,
    *,
    is_multiperiod: bool,
    duplicate_action_keys: set[tuple[str, str, NetworkAction]],
) -> str:
    period = _normalized_period_key(option.period_key)
    slot_entity_id = f"{option.entity_id}@{period}" if is_multiperiod else option.entity_id
    base_id = f"{slot_entity_id}:{option.action.value}"
    if (option.entity_id, period, option.action) in duplicate_action_keys:
        return f"{base_id}@{_lease_source_site_id(option) or 'unassigned'}"
    return base_id


def _production_option_id_map(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
    *,
    is_multiperiod: bool,
) -> dict[tuple[str, int], str]:
    """Build collision-free option IDs while preserving readable names when unique."""
    duplicate_action_keys = _duplicate_action_option_keys(options_by_entity)
    raw_entries: list[tuple[tuple[str, int], str]] = []
    counts: Counter[str] = Counter()
    for entity_id in sorted(options_by_entity):
        for index, option in enumerate(options_by_entity[entity_id]):
            raw_id = _production_option_id(
                option,
                is_multiperiod=is_multiperiod,
                duplicate_action_keys=duplicate_action_keys,
            )
            raw_entries.append(((entity_id, index), raw_id))
            counts[raw_id] += 1
    entity_ranks = {
        entity_id: rank for rank, entity_id in enumerate(sorted(options_by_entity))
    }
    used: set[str] = set()
    resolved: dict[tuple[str, int], str] = {}
    for (entity_id, index), raw_id in raw_entries:
        candidate = raw_id
        if counts[raw_id] > 1 or candidate in used:
            candidate = f"{raw_id}#{entity_ranks[entity_id]}:{index}"
            while candidate in used:
                candidate = f"{candidate}!"
        used.add(candidate)
        resolved[(entity_id, index)] = candidate
    return resolved


def _selection_key_set(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    selected_actions: tuple[ActionOption, ...],
) -> frozenset[tuple[str, int]]:
    selected_set = set(selected_actions)
    return frozenset(
        (entity_id, index)
        for entity_id, options in _canonical_options_by_entity(options_by_entity).items()
        for index, option in enumerate(options)
        if option in selected_set
    )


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
    excluded = {_action_signature_for_actions(
        primary.selected_actions, is_multiperiod=_is_multiperiod_domain(scenario.options_by_entity)
    )}
    excluded_selections = {_selection_key_set(scenario.options_by_entity, primary.selected_actions)}
    alternatives: list[NetworkPlanCandidate] = []
    for _ in range(alternative_limit):
        candidate_result = _solve_ortools_cp_sat(
            scenario,
            excluded_selections=excluded_selections,
        )
        if candidate_result.solver_status not in {STATUS_OPTIMAL, STATUS_FEASIBLE}:
            break
        candidate = _candidate_from_selected(
            sorted(
                candidate_result.selected_actions,
                key=lambda action: (action.entity_id, _period_sort_key(action.period_key)),
            ),
            scenario.constraints,
            100_000.0,
            options_by_entity=scenario.options_by_entity,
        )
        if candidate.action_signature in excluded:
            break
        alternatives.append(candidate)
        excluded.add(candidate.action_signature)
        excluded_selections.add(
            _selection_key_set(scenario.options_by_entity, candidate.actions)
        )
    return tuple(alternatives)


def _solve_ortools_cp_sat(
    scenario: NetPlanScenario,
    *,
    excluded_signatures: set[tuple[tuple[str, str], ...]] | None = None,
    excluded_selections: set[frozenset[tuple[str, int]]] | None = None,
) -> NetworkPlanSolveResult:
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        raise NetPlanSolverUnavailableError("OR-Tools CP-SAT runtime is unavailable") from exc
    _validate_option_domain(dict(scenario.options_by_entity))
    validate_periods_within_planning_horizon(
        scenario.options_by_entity,
        scenario.planning_horizon,
        evaluation_date=scenario.evaluation_date,
    )
    _require_declared_constraint_inputs(scenario.options_by_entity, scenario.constraints)
    if not scenario.options_by_entity or any(
        not options for options in scenario.options_by_entity.values()
    ):
        return _infeasible_primary(scenario)

    bounds = _selected_action_count_bounds(scenario.options_by_entity, scenario.constraints)
    if bounds is None:
        return _infeasible_primary(scenario)
    min_k, max_k = bounds
    constrain_count = min_k < max_k
    best_candidate: NetworkPlanCandidate | None = None
    saw_feasible_only = False
    for target_count in range(min_k, max_k + 1):
        status, selected = _solve_ortools_cp_sat_for_action_count(
            cp_model,
            scenario,
            fixed_action_count=target_count,
            constrain_count=constrain_count,
            excluded_signatures=excluded_signatures,
            excluded_selections=excluded_selections,
        )
        if status == cp_model.INFEASIBLE:
            continue
        if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
            raise NetPlanSolverUnavailableError(
                f"OR-Tools CP-SAT returned unsupported status {status!r}"
            )
        if status == cp_model.FEASIBLE:
            saw_feasible_only = True
        assert selected is not None
        candidate = _candidate_from_selected(
            selected, scenario.constraints, 100_000.0, options_by_entity=scenario.options_by_entity,
        )
        if best_candidate is None or _candidate_rank_key(
            candidate, risk_penalty=100_000.0
        ) < _candidate_rank_key(best_candidate, risk_penalty=100_000.0):
            best_candidate = candidate
    if best_candidate is None:
        return _infeasible_primary(scenario)
    return NetworkPlanSolveResult(
        modelled_constraint_classes=scenario.constraints.modelled_classes(),
        unmodelled_constraint_classes=scenario.constraints.unmodelled_classes(),
        solver_status=(STATUS_FEASIBLE if saw_feasible_only else STATUS_OPTIMAL),
        objective_value=best_candidate.objective_value,
        selected_actions=best_candidate.actions,
        expected_gross_margin=best_candidate.expected_gross_margin,
        budget_usage=best_candidate.budget_usage,
        average_risk=best_candidate.average_risk,
        capacity_delta=best_candidate.capacity_delta,
        action_counts=best_candidate.action_counts,
        binding_constraints=best_candidate.binding_constraints,
        solver_version=NETPLAN_PRODUCTION_SOLVER_VERSION,
    )


def _solve_ortools_cp_sat_for_action_count(
    cp_model: Any,
    scenario: NetPlanScenario,
    *,
    fixed_action_count: int,
    constrain_count: bool,
    excluded_signatures: set[tuple[tuple[str, str], ...]] | None = None,
    excluded_selections: set[frozenset[tuple[str, int]]] | None = None,
) -> tuple[Any, list[ActionOption] | None]:
    model = cp_model.CpModel()
    canonical_options = _canonical_options_by_entity(scenario.options_by_entity)
    variables = {
        (entity_id, index): model.new_bool_var(f"action_{entity_id}_{index}")
        for entity_id, options in canonical_options.items()
        for index, _option in enumerate(options)
    }
    entity_groups = _entity_period_groups(canonical_options)
    is_multiperiod = _is_multiperiod_domain(canonical_options)
    if constrain_count:
        model.add(sum(variables.values()) == fixed_action_count)

    # Per-period selection with terminal EXIT state continuity and candidate lifecycle.
    for entity_id, period_groups in entity_groups.items():
        for period_idx, (_period_key, members) in enumerate(period_groups):
            prior_exits = [
                variables[(entity_id, idx)]
                for prev_idx in range(period_idx)
                for idx, opt in period_groups[prev_idx][1]
                if opt.action is NetworkAction.EXIT
            ]
            model.add(
                sum(variables[(entity_id, idx)] for idx, _ in members) + sum(prior_exits) == 1
            )

        open_vars = [
            variables[(entity_id, idx)]
            for _p, members in period_groups
            for idx, opt in members
            if opt.action is NetworkAction.OPEN
        ]
        if len(open_vars) > 1:
            model.add(sum(open_vars) <= 1)
        if _is_candidate_entity_options(canonical_options[entity_id]):
            for period_idx, (_period_key, members) in enumerate(period_groups):
                prior_open_vars = [
                    variables[(entity_id, idx)]
                    for prev_idx in range(period_idx)
                    for idx, opt in period_groups[prev_idx][1]
                    if opt.action is NetworkAction.OPEN
                ]
                post_open_vars = [
                    variables[(entity_id, idx)]
                    for idx, opt in members
                    if _requires_prior_open_for_candidate(opt, is_multiperiod=is_multiperiod)
                ]
                if post_open_vars:
                    model.add(sum(post_open_vars) <= sum(prior_open_vars))
                defer_vars = [
                    variables[(entity_id, idx)]
                    for idx, opt in members
                    if _is_candidate_defer_option(opt)
                ]
                if defer_vars and prior_open_vars:
                    model.add(sum(defer_vars) + sum(prior_open_vars) <= 1)

    global_periods = _global_ordered_periods(canonical_options)
    period_to_idx = {pk: idx for idx, pk in enumerate(global_periods)}
    site_occ_terms: dict[tuple[int, str], list[Any]] = {}
    for entity_id, period_groups in entity_groups.items():
        entity_is_candidate = _is_candidate_entity_options(canonical_options[entity_id])
        site_ids = _entity_reachable_sites(entity_id, canonical_options[entity_id])
        entity_period_map = {pk: members for pk, members in period_groups}
        first_p_idx = period_to_idx[period_groups[0][0]]
        at_site = {
            (p_idx, s): model.new_bool_var(f"at_site_{entity_id}_{p_idx}_{s}")
            for p_idx in range(len(global_periods))
            for s in site_ids
        }
        for s in site_ids:
            for p_idx in range(first_p_idx):
                model.add(at_site[(p_idx, s)] == 0)
            model.add(
                at_site[(first_p_idx, s)]
                == (1 if (not entity_is_candidate and s == entity_id.strip()) else 0)
            )
        for p_idx, pk in enumerate(global_periods):
            members = entity_period_map.get(pk, ())
            if scenario.constraints.lease_constraint_active:
                for idx, opt in members:
                    if (
                        opt.action
                        in {
                            NetworkAction.KEEP,
                            NetworkAction.IMPROVE,
                            NetworkAction.MOVE,
                            NetworkAction.EXIT,
                        }
                        and not _is_candidate_defer_option(opt)
                    ):
                        src = _lease_source_site_id(opt)
                        if src in site_ids:
                            model.add(variables[(entity_id, idx)] <= at_site[(p_idx, src)])
                        else:
                            model.add(variables[(entity_id, idx)] == 0)
            leave_all = [
                variables[(entity_id, idx)]
                for idx, opt in members
                if opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}
            ]
            leave_expr = sum(leave_all) if leave_all else 0
            for s in site_ids:
                enter_s = [
                    variables[(entity_id, idx)]
                    for idx, opt in members
                    if opt.action in {NetworkAction.OPEN, NetworkAction.MOVE}
                    and _occupied_destination_site_id(opt) == s
                ]
                if enter_s:
                    enter_expr = sum(enter_s)
                    occ_var = model.new_bool_var(f"occ_{entity_id}_{p_idx}_{s}")
                    model.add(occ_var >= at_site[(p_idx, s)])
                    model.add(occ_var >= enter_expr)
                    site_occ_terms.setdefault((p_idx, s), []).append(occ_var)
                else:
                    enter_expr = 0
                    site_occ_terms.setdefault((p_idx, s), []).append(at_site[(p_idx, s)])
                if p_idx >= first_p_idx and p_idx + 1 < len(global_periods):
                    if members:
                        model.add(at_site[(p_idx + 1, s)] >= enter_expr)
                        model.add(at_site[(p_idx + 1, s)] <= 1 - leave_expr + enter_expr)
                        model.add(at_site[(p_idx + 1, s)] <= at_site[(p_idx, s)] + enter_expr)
                        model.add(at_site[(p_idx + 1, s)] >= at_site[(p_idx, s)] - leave_expr)
                    else:
                        model.add(at_site[(p_idx + 1, s)] == at_site[(p_idx, s)])

    for (_p_idx, _s), terms in sorted(site_occ_terms.items()):
        if len(terms) > 1:
            model.add(sum(terms) <= 1)

    if scenario.constraints.lease_constraint_active and len(global_periods) > 1:
        lease_use_vars: dict[tuple[int, str], list[Any]] = {}
        lease_term_vars: dict[tuple[int, str], list[Any]] = {}
        lease_sites: set[str] = set()
        for entity_id, period_groups in entity_groups.items():
            for pk, members in period_groups:
                p_idx = period_to_idx[pk]
                for idx, opt in members:
                    if (
                        opt.action
                        in {
                            NetworkAction.KEEP,
                            NetworkAction.IMPROVE,
                            NetworkAction.MOVE,
                            NetworkAction.EXIT,
                        }
                        and not _is_candidate_defer_option(opt)
                    ):
                        src = _lease_source_site_id(opt)
                        if src is None:
                            continue
                        lease_sites.add(src)
                        lease_use_vars.setdefault((p_idx, src), []).append(variables[(entity_id, idx)])
                        if opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}:
                            lease_term_vars.setdefault((p_idx, src), []).append(
                                variables[(entity_id, idx)]
                            )
        for site in sorted(lease_sites):
            for prev_p in range(len(global_periods)):
                term_vars = lease_term_vars.get((prev_p, site))
                if not term_vars:
                    continue
                for next_p in range(prev_p + 1, len(global_periods)):
                    use_vars = lease_use_vars.get((next_p, site))
                    if use_vars:
                        model.add(sum(term_vars) + sum(use_vars) <= 1)

    if scenario.constraints.lease_constraint_active:
        for entity_id, options in canonical_options.items():
            for index, option in enumerate(options):
                if not _option_is_lease_admissible(option, scenario.constraints):
                    model.add(variables[(entity_id, index)] == 0)
    for _site_id, members in _destination_site_option_groups(canonical_options).items():
        model.add(sum(variables[(entity_id, index)] for entity_id, index in members) <= 1)

    all_var_keys = list(variables)
    for selection in sorted(excluded_selections or (), key=lambda sel: sorted(sel)):
        model.add(
            sum(1 - variables[key] for key in sorted(selection))
            + sum(variables[key] for key in all_var_keys if key not in selection)
            >= 1
        )
    for signature in sorted(excluded_signatures or ()):
        sig_has_period_keys = not all(
            key in canonical_options
            and not (
                "@" in key
                and key.rsplit("@", 1)[0] in canonical_options
                and any(
                    _normalized_period_key(opt.period_key)
                    == _normalized_period_key(key.rsplit("@", 1)[1])
                    for opt in canonical_options[key.rsplit("@", 1)[0]]
                )
            )
            for key, _action in signature
        )
        matched_groups = [
            [
                variables[(entity_id, index)]
                for index, option in enumerate(canonical_options[entity_id])
                if option.action.value == action
                and (
                    not sig_has_period_keys
                    or _normalized_period_key(option.period_key) == key.rsplit("@", 1)[1]
                )
            ]
            for key, action in signature
            for entity_id in (key.rsplit("@", 1)[0] if sig_has_period_keys and "@" in key else key,)
            if entity_id in canonical_options
        ]
        if len(matched_groups) == len(signature) and all(matched_groups):
            selected_variables = [var for group in matched_groups for var in group]
            if selected_variables:
                model.add(sum(selected_variables) <= len(signature) - 1)

    for period_key, ceiling in (
        (None, scenario.constraints.max_budget),
        *sorted(
            scenario.constraints.max_budget_by_period.items(),
            key=lambda item: _period_sort_key(item[0]),
        ),
    ):
        members = [
            ((entity_id, index), _effective_budget_cost(option, scenario.constraints))
            for entity_id, options in canonical_options.items()
            for index, option in enumerate(options)
            if period_key is None or _normalized_period_key(option.period_key) == period_key
        ]
        *costs, integer_ceiling = _scaled_integer_values(
            [*(value for _key, value in members), ceiling]
        )
        model.add(
            sum(
                variables[key] * cost
                for (key, _value), cost in zip(members, costs, strict=True)
            )
            <= integer_ceiling
        )
    if scenario.constraints.min_expected_gross_margin is not None:
        members = [
            ((entity_id, index), float(option.expected_gross_margin))
            for entity_id, options in canonical_options.items()
            for index, option in enumerate(options)
        ]
        *margins, integer_floor = _scaled_integer_values(
            [
                *(value for _key, value in members),
                scenario.constraints.min_expected_gross_margin,
            ]
        )
        model.add(
            sum(
                variables[key] * margin
                for (key, _value), margin in zip(members, margins, strict=True)
            )
            >= integer_floor
        )
    if scenario.constraints.min_capacity_delta is not None:
        model.add(
            sum(
                variables[(entity_id, index)] * option.capacity_delta
                for entity_id, options in canonical_options.items()
                for index, option in enumerate(options)
            )
            >= scenario.constraints.min_capacity_delta
        )
    if scenario.constraints.max_average_risk is not None:
        max_risk_dec = _decimal_value(scenario.constraints.max_average_risk)
        risk_members = [
            ((entity_id, index), _decimal_value(option.risk_score) - max_risk_dec)
            for entity_id, options in canonical_options.items()
            for index, option in enumerate(options)
        ]
        *risk_costs, risk_ceiling = _scaled_integer_values_decimal(
            [*(value for _key, value in risk_members), Decimal("0")]
        )
        model.add(
            sum(
                variables[key] * cost
                for (key, _value), cost in zip(risk_members, risk_costs, strict=True)
            )
            <= risk_ceiling
        )
    for action, minimum in sorted(
        scenario.constraints.min_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        model.add(
            sum(
                variables[(entity_id, index)]
                for entity_id, options in canonical_options.items()
                for index, option in enumerate(options)
                if option.action is action
            )
            >= minimum
        )
    for action, maximum in sorted(
        scenario.constraints.max_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        model.add(
            sum(
                variables[(entity_id, index)]
                for entity_id, options in canonical_options.items()
                for index, option in enumerate(options)
                if option.action is action
            )
            <= maximum
        )

    # ODP-FR-NET-002 in the production solver.
    for attribute, cap, label, period_caps in (
        (
            "construction_days",
            scenario.constraints.max_construction_days,
            "max_construction_days",
            scenario.constraints.max_construction_days_by_period,
        ),
        (
            "equipment_units",
            scenario.constraints.max_equipment_units,
            "max_equipment_units",
            scenario.constraints.max_equipment_units_by_period,
        ),
        (
            "labour_headcount",
            scenario.constraints.max_labour_headcount,
            "max_labour_headcount",
            scenario.constraints.max_labour_headcount_by_period,
        ),
    ):
        if cap is not None:
            _require_declared_resource(canonical_options, attribute, label)
        for period_key, ceiling in (
            (None, cap),
            *sorted(period_caps.items(), key=lambda item: _period_sort_key(item[0])),
        ):
            if ceiling is None:
                continue
            members = [
                ((entity_id, index), float(getattr(option, attribute)))
                for entity_id, options in canonical_options.items()
                for index, option in enumerate(options)
                if period_key is None or _normalized_period_key(option.period_key) == period_key
            ]
            *costs, integer_ceiling = _scaled_integer_values(
                [*(value for _key, value in members), ceiling]
            )
            model.add(
                sum(variables[key] * cost for (key, _value), cost in zip(members, costs, strict=True))
                <= integer_ceiling
            )

    if scenario.constraints.min_coverage_delta is not None:
        _require_declared_resource(
            canonical_options, "coverage_delta", "min_coverage_delta"
        )
        members = [
            ((entity_id, index), float(option.coverage_delta))
            for entity_id, options in canonical_options.items()
            for index, option in enumerate(options)
        ]
        *deltas, integer_floor = _scaled_integer_values(
            [*(value for _key, value in members), scenario.constraints.min_coverage_delta]
        )
        model.add(
            sum(
                variables[key] * delta
                for (key, _value), delta in zip(members, deltas, strict=True)
            )
            >= integer_floor
        )

    if scenario.constraints.max_open_per_dilution_zone is not None:
        _require_open_options_declare_zone(canonical_options)
        zones = {
            option.dilution_zone_id
            for options in canonical_options.values()
            for option in options
            if option.action is NetworkAction.OPEN
        }
        for zone in sorted(zones):
            model.add(
                sum(
                    variables[(entity_id, index)]
                    for entity_id, options in canonical_options.items()
                    for index, option in enumerate(options)
                    if option.action is NetworkAction.OPEN
                    and option.dilution_zone_id == zone
                )
                <= scenario.constraints.max_open_per_dilution_zone
            )
    obj_members = [
        (
            (entity_id, index),
            _decimal_value(option.expected_gross_margin) * fixed_action_count
            - _decimal_value(100_000.0) * _decimal_value(option.risk_score),
        )
        for entity_id, options in canonical_options.items()
        for index, option in enumerate(options)
    ]
    obj_coeffs = _scaled_integer_values_decimal([value for _key, value in obj_members])
    model.maximize(
        sum(
            variables[key] * coeff
            for (key, _value), coeff in zip(obj_members, obj_coeffs, strict=True)
        )
    )
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 42
    status = solver.solve(model)
    if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
        return status, None
    selected = sorted(
        (
            option
            for entity_id, options in canonical_options.items()
            for index, option in enumerate(options)
            if solver.value(variables[(entity_id, index)])
        ),
        key=lambda option: (option.entity_id, _period_sort_key(option.period_key)),
    )
    return status, selected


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
    is_multiperiod = _is_multiperiod_domain(scenario.options_by_entity)
    option_ids = _production_option_id_map(
        scenario.options_by_entity,
        is_multiperiod=is_multiperiod,
    )
    options: dict[str, list[ScenarioActionOption]] = {}
    for entity_id in sorted(scenario.options_by_entity):
        for index, option in enumerate(scenario.options_by_entity[entity_id]):
            period = _normalized_period_key(option.period_key)
            slot_entity_id = f"{entity_id}@{period}" if is_multiperiod else entity_id
            dest_site = option.destination_site_id or (
                option.entity_id if option.action is NetworkAction.OPEN else None
            )
            options.setdefault(slot_entity_id, []).append(
                ScenarioActionOption(
                    option_id=option_ids[(entity_id, index)],
                    entity_id=slot_entity_id,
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
                    destination_site_id=dest_site,
                )
            )
    grouped_options = {key: tuple(items) for key, items in options.items()}
    minimums = (
        {"expected": scenario.constraints.min_expected_gross_margin}
        if scenario.constraints.min_expected_gross_margin is not None
        else {}
    )
    return solve_robust_network_plan(
        options_by_entity=grouped_options,
        scenarios=scenarios,
        constraints=RobustNetPlanConstraints(
            max_budget=scenario.constraints.max_budget,
            min_value_by_scenario=minimums,
            min_capacity_delta=scenario.constraints.min_capacity_delta,
            max_average_risk=scenario.constraints.max_average_risk,
            min_action_counts=dict(
                sorted(
                    scenario.constraints.min_action_counts.items(),
                    key=lambda item: item[0].value,
                )
            ),
            max_action_counts=dict(
                sorted(
                    scenario.constraints.max_action_counts.items(),
                    key=lambda item: item[0].value,
                )
            ),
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
