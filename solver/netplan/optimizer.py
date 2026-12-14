"""CP-SAT-compatible NetPlan optimizer.

The production contract calls for CP-SAT style constrained optimization. This
repo intentionally keeps runtime dependencies small, so the first solver uses a
deterministic exhaustive search over discrete action options. The public result
surface mirrors a CP-SAT solve: status, objective, binding constraints,
alternative plans, and structured infeasibility diagnostics.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import product
from math import gcd, lcm
from typing import Any

from solver.netplan.lease import parse_planning_horizon
from solver.netplan.model import (
    BUSINESS_UAT_UNVERIFIED,
    BUSINESS_UAT_VERIFIED,
    GOVERNED_DISABLED,
    GOVERNED_ENABLED,
    ActionOption,
    ConstraintClass,
    InfeasibilityDiagnosis,
    LeaseAdmissibilityStatus,
    ManagementApprovalExpectation,
    ManagementApprovalReceiptVerifier,
    ManagementBaselineComparisonReceipt,
    ManagementBaselineInput,
    NetPlanConstraints,
    NetworkAction,
    canonical_sha256,
)
from solver.process_isolation import run_in_process_isolation


def _pywraplp():  # noqa: D401
    """Import ortools lazily.

    ortools is a heavy optional dependency only needed to *run* a solve. Importing
    this module must not require it: it is pulled transitively into the API startup
    path (persistence -> modules.netplan -> solver.netplan) and the API container
    ships without ortools. Deferring the import keeps API boot independent of it.
    """
    from ortools.linear_solver import pywraplp

    return pywraplp


SOLVER_VERSION = "netplan-ortools-mip-v2"
STATUS_OPTIMAL = "optimal"
STATUS_FEASIBLE = "feasible"
STATUS_INFEASIBLE = "infeasible"
DEFAULT_ALTERNATIVE_LIMIT = 3
# Technical safety bound for the existing exhaustive reference/independent
# checker, not a business feasibility constraint. CP-SAT solves are not capped.
MAX_INDEPENDENT_DECISION_COMBINATIONS = 100_000


class _IndependentSearchLimit(ValueError):
    pass


@dataclass(frozen=True)
class NetworkPlanCandidate:
    actions: tuple[ActionOption, ...]
    objective_value: float
    expected_gross_margin: float
    budget_usage: float
    average_risk: float
    capacity_delta: int
    action_counts: dict[NetworkAction, int]
    binding_constraints: tuple[str, ...]
    # No default: a candidate that does not say which of ODP-FR-NET-002's eight
    # classes bound it must not be constructible. An empty tuple default would
    # let a new construction site disclose nothing and still serialize a plan
    # whose two class arrays are present and well-typed, which reads downstream
    # as "verified against nothing" rather than as a missing declaration.
    modelled_constraint_classes: tuple[ConstraintClass, ...]
    unmodelled_constraint_classes: tuple[ConstraintClass, ...]

    @property
    def action_signature(self) -> tuple[tuple[str, str], ...]:
        return _action_signature_for_actions(self.actions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "actions": [action.to_dict() for action in self.actions],
            "objective_value": self.objective_value,
            "expected_gross_margin": self.expected_gross_margin,
            "budget_usage": self.budget_usage,
            "average_risk": self.average_risk,
            "capacity_delta": self.capacity_delta,
            "action_counts": {k.value: v for k, v in self.action_counts.items()},
            "binding_constraints": list(self.binding_constraints),
            "modelled_constraint_classes": [c.value for c in self.modelled_constraint_classes],
            "unmodelled_constraint_classes": [c.value for c in self.unmodelled_constraint_classes],
        }


@dataclass(frozen=True)
class NetworkPlanSolveResult:
    solver_status: str
    objective_value: float
    selected_actions: tuple[ActionOption, ...]
    expected_gross_margin: float
    budget_usage: float
    average_risk: float
    capacity_delta: int
    action_counts: dict[NetworkAction, int]
    binding_constraints: tuple[str, ...]
    alternatives: tuple[NetworkPlanCandidate, ...] = ()
    infeasible: bool = False
    diagnostics: tuple[InfeasibilityDiagnosis, ...] = ()
    solver_version: str = SOLVER_VERSION

    # Which of ODP-FR-NET-002's eight hard-constraint classes this solve
    # actually bound. A plan is only feasible with respect to these; the
    # complement is what the answer says nothing about. Without this pair a
    # plan constrained by capital alone and a plan constrained by all eight
    # come back looking the same, which is how a schedule the construction
    # crew cannot deliver gets reported as feasible with its binding
    # constraints neatly listed.
    modelled_constraint_classes: tuple[ConstraintClass, ...] = ()
    unmodelled_constraint_classes: tuple[ConstraintClass, ...] = ()

    @property
    def alternative_plan_available(self) -> bool:
        return bool(self.alternatives)

    def to_dict(self) -> dict[str, Any]:
        return {
            "solver_status": self.solver_status,
            "objective_value": self.objective_value,
            "selected_actions": [action.to_dict() for action in self.selected_actions],
            "expected_gross_margin": self.expected_gross_margin,
            "budget_usage": self.budget_usage,
            "average_risk": self.average_risk,
            "capacity_delta": self.capacity_delta,
            "action_counts": {k.value: v for k, v in self.action_counts.items()},
            "binding_constraints": list(self.binding_constraints),
            "alternative_plan_available": self.alternative_plan_available,
            "alternatives": [candidate.to_dict() for candidate in self.alternatives],
            "infeasible": self.infeasible,
            "diagnostics": [diagnosis.to_dict() for diagnosis in self.diagnostics],
            "solver_version": self.solver_version,
            "modelled_constraint_classes": [c.value for c in self.modelled_constraint_classes],
            "unmodelled_constraint_classes": [c.value for c in self.unmodelled_constraint_classes],
        }


def _require_open_options_declare_zone(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
) -> None:
    """Refuse a dilution cap that some OPEN options can walk past.

    The cap counts OPEN actions per catchment, so an OPEN option with a blank
    ``dilution_zone_id`` is in no catchment and is bound by nothing. With mixed
    metadata the constraint still binds -- on the options that declared a zone --
    which is worse than not binding at all: the solve reports DILUTION as
    modelled and the undeclared openings are exactly the ones nobody counted.

    An earlier version of this check only refused when *no* OPEN option declared
    a zone. That caught the empty case and missed the mixed one, which is the
    case that actually occurs.
    """
    undeclared = sorted(
        entity_id
        for entity_id, options in options_by_entity.items()
        for option in options
        if option.action is NetworkAction.OPEN and not option.dilution_zone_id
    )
    if undeclared:
        raise ValueError(
            "max_open_per_dilution_zone is set but "
            f"{len(undeclared)} OPEN option(s) declare no dilution_zone_id: "
            f"{', '.join(undeclared[:5])}{' ...' if len(undeclared) > 5 else ''}. "
            "An opening in no catchment is bound by no cap."
        )


def _require_declared_resource(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    attribute: str,
    cap_label: str,
) -> None:
    """Refuse a cap whose per-option cost some option does not declare.

    ``None`` means "not supplied"; ``0.0`` means "measured, consumes none".
    Reading the first as the second would let an option with an uncounted cost
    into a plan that then reports itself as within the cap.
    """
    missing = sorted(
        f"{entity_id}:{option.action.value}"
        for entity_id, options in options_by_entity.items()
        for option in options
        if getattr(option, attribute) is None
    )
    if missing:
        raise ValueError(
            f"{cap_label} is set but {len(missing)} option(s) declare no {attribute}: "
            f"{', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}"
        )


def _require_lease_admissibility(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
) -> None:
    """Refuse a lease-constrained solve if any option lacks lease evaluation.

    Missing (`None`) is fail-closed, never assumed admissible or zero-penalty.
    """
    missing = sorted(
        f"{entity_id}:{option.action.value}"
        for entity_id, options in options_by_entity.items()
        for option in options
        if option.lease_admissibility is None
    )
    if missing:
        raise ValueError(
            "enforce_lease_admissibility is set but "
            f"{len(missing)} option(s) declare no lease_admissibility: "
            f"{', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}"
        )


def _option_is_lease_admissible(
    option: ActionOption,
    constraints: NetPlanConstraints,
) -> bool:
    """Single source of truth for per-option lease admissibility in both solvers."""
    if not constraints.lease_constraint_active:
        return True
    result = option.lease_admissibility
    if result is None or not result.is_admissible:
        return False
    if (
        constraints.max_lease_overlap_days is not None
        and result.overlap_window_days is not None
        and result.overlap_window_days > constraints.max_lease_overlap_days
    ):
        return False
    return True


def _effective_budget_cost(
    option: ActionOption,
    constraints: NetPlanConstraints,
) -> float:
    """Return the budget cost enforced by both MIP and CP-SAT solvers."""
    if (
        constraints.lease_constraint_active
        and option.lease_admissibility is not None
        and option.lease_admissibility.adjusted_budget_cost is not None
    ):
        return round(float(option.lease_admissibility.adjusted_budget_cost), 2)
    return float(option.budget_cost)


def _lease_cost_surcharge(
    option: ActionOption,
    constraints: NetPlanConstraints,
) -> float:
    """Return the incremental budget cost attributable specifically to lease terms/penalties."""
    if not constraints.lease_constraint_active:
        return 0.0
    result = option.lease_admissibility
    if result is None or result.adjusted_budget_cost is None:
        return 0.0
    if result.lease_cost_delta is not None:
        return max(0.0, round(float(result.lease_cost_delta), 2))
    effective = round(float(result.adjusted_budget_cost), 2)
    if result.status is LeaseAdmissibilityStatus.PENALTY_REQUIRED:
        if effective > float(option.budget_cost):
            return round(effective - float(option.budget_cost), 2)
        return effective
    return max(0.0, round(effective - float(option.budget_cost), 2))


def _base_budget_cost(
    option: ActionOption,
    constraints: NetPlanConstraints,
) -> float:
    """Return the non-lease base budget cost for an option."""
    effective = _effective_budget_cost(option, constraints)
    surcharge = _lease_cost_surcharge(option, constraints)
    return max(0.0, round(effective - surcharge, 2))


def _occupied_destination_site_id(option: ActionOption) -> str | None:
    """Return the physical destination/candidate site occupied if this option is chosen.

    OPEN occupies its candidate site (``destination_site_id`` or ``entity_id``).
    MOVE occupies its declared ``destination_site_id`` (if any).
    KEEP, IMPROVE, and EXIT do not occupy a candidate destination site.
    """
    if option.action is NetworkAction.OPEN:
        site = (option.destination_site_id or option.entity_id).strip()
        return site or None
    if option.action is NetworkAction.MOVE:
        site = (option.destination_site_id or "").strip()
        return site or None
    return None


def _destination_site_option_groups(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]],
) -> dict[str, tuple[tuple[str, int], ...]]:
    """Group ``(entity_id, option_index)`` pairs competing for the same destination site.

    Enforces single-occupancy mutual exclusion across candidate OPEN and store
    MOVE actions (including multiple stores moving into the same candidate site).
    """
    grouped: defaultdict[str, list[tuple[str, int]]] = defaultdict(list)
    for entity_id in sorted(options_by_entity):
        for index, option in enumerate(options_by_entity[entity_id]):
            site_id = _occupied_destination_site_id(option)
            if site_id is not None:
                grouped[site_id].append((entity_id, index))
    return {
        site_id: tuple(members)
        for site_id, members in sorted(grouped.items())
        if len(members) > 1
    }


def _has_destination_site_conflict(selected: Sequence[ActionOption]) -> bool:
    """Return True if two selected actions occupy the same physical destination site."""
    occupied: set[str] = set()
    for option in selected:
        site_id = _occupied_destination_site_id(option)
        if site_id is None:
            continue
        if site_id in occupied:
            return True
        occupied.add(site_id)
    return False


def _scaled_integer_values(values: Sequence[float]) -> tuple[int, ...]:
    """Losslessly scale declared decimal values, never round a hard constraint.

    CP-SAT uses these same coefficients that independent resource checks use.
    Reject unrepresentable int64 expressions rather than relaxing a constraint.
    """
    ratios = [Decimal(str(value)).as_integer_ratio() for value in values]
    denominator = lcm(*(den for _num, den in ratios))
    integers = [num * (denominator // den) for num, den in ratios]
    divisor = gcd(*integers) or 1
    integers = [value // divisor for value in integers]
    if sum(abs(value) for value in integers) >= (1 << 62):
        raise ValueError("hard constraint precision/range exceeds CP-SAT int64 capacity")
    return tuple(integers)


def _decimal_value(value: float) -> Decimal:
    return Decimal(str(value))


def _decimal_sum(values: Sequence[float]) -> Decimal:
    return sum((_decimal_value(value) for value in values), Decimal("0"))


def _decimal_exceeds_cap(values: Sequence[float], cap: float) -> bool:
    return _decimal_sum(values) > _decimal_value(cap)


def _decimal_below_floor(values: Sequence[float], floor: float) -> bool:
    return _decimal_sum(values) < _decimal_value(floor)


def _normalized_period_key(period_key: str) -> str:
    return str(period_key or "").strip()


def _period_sort_key(period_key: str) -> tuple[int, Any, ...]:
    cleaned = _normalized_period_key(period_key)
    if not cleaned:
        return (0, "", "", "")
    try:
        start_date, end_date = parse_planning_horizon(cleaned)
    except ValueError:
        return (2, cleaned)
    return (1, start_date, end_date, cleaned)


def _ordered_periods(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> tuple[str, ...]:
    periods = {
        _normalized_period_key(option.period_key)
        for options in options_by_entity.values()
        for option in options
        if _normalized_period_key(option.period_key)
    }
    return tuple(sorted(periods, key=_period_sort_key))


def _is_multiperiod_domain(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> bool:
    if len(_ordered_periods(options_by_entity)) > 1:
        return True
    return any(
        len({_normalized_period_key(option.period_key) for option in options}) > 1
        for options in options_by_entity.values()
    )


def _entity_period_groups(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> dict[str, tuple[tuple[str, tuple[tuple[int, ActionOption], ...]], ...]]:
    grouped: dict[str, tuple[tuple[str, tuple[tuple[int, ActionOption], ...]], ...]] = {}
    for entity_id in sorted(options_by_entity):
        by_period: defaultdict[str, list[tuple[int, ActionOption]]] = defaultdict(list)
        for index, option in enumerate(options_by_entity[entity_id]):
            by_period[_normalized_period_key(option.period_key)].append((index, option))
        ordered_periods = sorted(by_period, key=_period_sort_key)
        grouped[entity_id] = tuple(
            (period, tuple(by_period[period])) for period in ordered_periods
        )
    return grouped


def _decision_slot_count(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> int:
    return sum(
        len(periods) for periods in _entity_period_groups(options_by_entity).values()
    )


def _is_candidate_entity_options(options: Sequence[ActionOption]) -> bool:
    return any(
        option.action is NetworkAction.OPEN or "defer_candidate_site" in option.notes
        for option in options
    )


def _action_signature_for_actions(
    actions: Sequence[ActionOption],
) -> tuple[tuple[str, str], ...]:
    non_empty_periods = {
        _normalized_period_key(action.period_key)
        for action in actions
        if _normalized_period_key(action.period_key)
    }
    has_duplicate_entities = len({action.entity_id for action in actions}) != len(actions)
    if len(non_empty_periods) > 1 or has_duplicate_entities:
        return tuple(
            sorted(
                (
                    f"{action.entity_id}@{_normalized_period_key(action.period_key)}",
                    action.action.value,
                )
                for action in actions
            )
        )
    return tuple(sorted((action.entity_id, action.action.value) for action in actions))


def _require_sequencing_inputs(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
    constraints: NetPlanConstraints,
) -> None:
    if not constraints.sequencing_constraint_active:
        return
    if any(
        not _normalized_period_key(option.period_key)
        for options in options_by_entity.values()
        for option in options
    ):
        raise ValueError(
            "per-period / sequencing constraints require every option to declare a non-empty period_key"
        )
    periods = set(_ordered_periods(options_by_entity))
    if constraints.enforce_multiperiod_sequencing and len(periods) < 2:
        raise ValueError(
            "enforce_multiperiod_sequencing requires at least two distinct period_key values"
        )
    for label, cap_map, attr in (
        ("max_budget_by_period", constraints.max_budget_by_period, None),
        (
            "max_construction_days_by_period",
            constraints.max_construction_days_by_period,
            "construction_days",
        ),
        (
            "max_equipment_units_by_period",
            constraints.max_equipment_units_by_period,
            "equipment_units",
        ),
        (
            "max_labour_headcount_by_period",
            constraints.max_labour_headcount_by_period,
            "labour_headcount",
        ),
    ):
        if not cap_map:
            continue
        unknown = sorted(set(cap_map) - periods)
        if unknown:
            raise ValueError(
                f"{label} references period_key(s) absent from scenario options: {', '.join(unknown)}"
            )
        if attr is not None:
            missing = sorted(
                f"{entity_id}@{_normalized_period_key(option.period_key)}:{option.action.value}"
                for entity_id, options in options_by_entity.items()
                for option in options
                if _normalized_period_key(option.period_key) in cap_map
                and getattr(option, attr) is None
            )
            if missing:
                raise ValueError(
                    f"{label} is set but {len(missing)} option(s) declare no {attr}: "
                    f"{', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}"
                )


def _has_state_continuity_violation(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
) -> bool:
    by_entity: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for option in selected:
        by_entity[option.entity_id].append(option)

    if options_by_entity is not None and set(by_entity) != set(options_by_entity):
        return True

    expected_groups = (
        _entity_period_groups(options_by_entity) if options_by_entity is not None else None
    )

    for entity_id, actions in by_entity.items():
        periods = [_normalized_period_key(a.period_key) for a in actions]
        if len(periods) != len(set(periods)):
            return True
        ordered = sorted(actions, key=lambda a: _period_sort_key(a.period_key))
        ordered_periods = [_normalized_period_key(a.period_key) for a in ordered]

        open_count = sum(1 for a in ordered if a.action is NetworkAction.OPEN)
        if open_count > 1:
            return True

        is_candidate = (
            _is_candidate_entity_options(options_by_entity[entity_id])
            if options_by_entity is not None and entity_id in options_by_entity
            else _is_candidate_entity_options(ordered)
        )
        opened = False
        exited_index: int | None = None
        for idx, action in enumerate(ordered):
            if action.action is NetworkAction.EXIT:
                if is_candidate and not opened:
                    return True
                exited_index = idx
                if idx < len(ordered) - 1:
                    return True
                break
            if action.action is NetworkAction.OPEN:
                opened = True
            elif is_candidate and action.action in {NetworkAction.IMPROVE, NetworkAction.MOVE}:
                if not opened:
                    return True

        if expected_groups is not None:
            expected_periods = [period for period, _ in expected_groups[entity_id]]
            if exited_index is not None:
                if ordered_periods != expected_periods[: exited_index + 1]:
                    return True
            else:
                if ordered_periods != expected_periods:
                    return True
    return False


def _filter_options_for_search(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
) -> dict[str, tuple[ActionOption, ...]]:
    """Prune options that are provably impossible in any feasible portfolio."""
    all_options = [opt for opts in options_by_entity.values() for opt in opts]
    all_non_neg_budget = all(
        _decimal_value(_effective_budget_cost(opt, constraints)) >= 0 for opt in all_options
    )
    period_non_neg_budget = {
        pk: all(
            _decimal_value(_effective_budget_cost(opt, constraints)) >= 0
            for opt in all_options
            if _normalized_period_key(opt.period_key) == pk
        )
        for pk in constraints.max_budget_by_period
    }
    resource_specs = (
        ("construction_days", constraints.max_construction_days, constraints.max_construction_days_by_period),
        ("equipment_units", constraints.max_equipment_units, constraints.max_equipment_units_by_period),
        ("labour_headcount", constraints.max_labour_headcount, constraints.max_labour_headcount_by_period),
    )
    resource_non_neg_global = {
        attr: all(
            getattr(opt, attr) is None or _decimal_value(float(getattr(opt, attr))) >= 0
            for opt in all_options
        )
        for attr, cap, _pcaps in resource_specs
        if cap is not None
    }
    resource_non_neg_period = {
        (attr, pk): all(
            getattr(opt, attr) is None or _decimal_value(float(getattr(opt, attr))) >= 0
            for opt in all_options
            if _normalized_period_key(opt.period_key) == pk
        )
        for attr, _cap, pcaps in resource_specs
        for pk in pcaps
    }
    max_budget_dec = _decimal_value(constraints.max_budget)
    filtered: dict[str, tuple[ActionOption, ...]] = {}
    for entity_id, options in options_by_entity.items():
        kept: list[ActionOption] = []
        for opt in options:
            if constraints.lease_constraint_active and not _option_is_lease_admissible(opt, constraints):
                continue
            if constraints.max_action_counts.get(opt.action) == 0:
                continue
            if (
                opt.action is NetworkAction.OPEN
                and constraints.max_open_per_dilution_zone is not None
                and (not opt.dilution_zone_id or constraints.max_open_per_dilution_zone <= 0)
            ):
                continue
            if constraints.min_coverage_delta is not None and opt.coverage_delta is None:
                continue
            period_key = _normalized_period_key(opt.period_key)
            eff_cost_dec = _decimal_value(_effective_budget_cost(opt, constraints))
            if all_non_neg_budget and eff_cost_dec > max_budget_dec:
                continue
            if (
                period_key in constraints.max_budget_by_period
                and period_non_neg_budget[period_key]
                and eff_cost_dec > _decimal_value(constraints.max_budget_by_period[period_key])
            ):
                continue
            resource_blocked = False
            for attr, cap, pcaps in resource_specs:
                val = getattr(opt, attr)
                if cap is not None:
                    if val is None:
                        resource_blocked = True
                        break
                    if resource_non_neg_global[attr] and _decimal_value(float(val)) > _decimal_value(cap):
                        resource_blocked = True
                        break
                if period_key in pcaps:
                    if val is None:
                        resource_blocked = True
                        break
                    if (
                        resource_non_neg_period[(attr, period_key)]
                        and _decimal_value(float(val)) > _decimal_value(pcaps[period_key])
                    ):
                        resource_blocked = True
                        break
            if resource_blocked:
                continue
            kept.append(opt)
        filtered[entity_id] = tuple(kept)
    return filtered


def _entity_trajectories(
    options: tuple[ActionOption, ...],
    *,
    full_options: tuple[ActionOption, ...] | None = None,
    max_trajectories: int | None = None,
) -> list[tuple[ActionOption, ...]]:
    ref_options = full_options if full_options is not None else options
    ordered_periods = sorted(
        {_normalized_period_key(option.period_key) for option in ref_options},
        key=_period_sort_key,
    )
    by_period: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for option in options:
        by_period[_normalized_period_key(option.period_key)].append(option)
    period_lists = [by_period.get(p, []) for p in ordered_periods]
    is_candidate = _is_candidate_entity_options(ref_options)
    trajectories: list[tuple[ActionOption, ...]] = []

    def _append_trajectory(traj: tuple[ActionOption, ...]) -> None:
        trajectories.append(traj)
        if max_trajectories is not None and len(trajectories) > max_trajectories:
            raise _IndependentSearchLimit(
                "independent NetPlan search exceeds "
                f"{max_trajectories} decision combinations; "
                "reduce scenario size for exhaustive verification"
            )

    def _walk(idx: int, opened: bool, acc: list[ActionOption]) -> None:
        if idx >= len(period_lists):
            _append_trajectory(tuple(acc))
            return
        for opt in period_lists[idx]:
            if opt.action is NetworkAction.OPEN:
                if opened:
                    continue
                acc.append(opt)
                _walk(idx + 1, True, acc)
                acc.pop()
            elif opt.action is NetworkAction.EXIT:
                if is_candidate and not opened:
                    continue
                acc.append(opt)
                _append_trajectory(tuple(acc))
                acc.pop()
            elif opt.action in {NetworkAction.IMPROVE, NetworkAction.MOVE}:
                if is_candidate and not opened:
                    continue
                acc.append(opt)
                _walk(idx + 1, opened, acc)
                acc.pop()
            else:
                acc.append(opt)
                _walk(idx + 1, opened, acc)
                acc.pop()

    _walk(0, False, [])
    return trajectories


def _candidate_from_selected(
    selected: list[ActionOption],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    *,
    decision_slot_count: int | None = None,
) -> NetworkPlanCandidate:
    expected_gm = float(_decimal_sum([option.expected_gross_margin for option in selected]))
    budget = float(_decimal_sum([_effective_budget_cost(option, constraints) for option in selected]))
    divisor = decision_slot_count if decision_slot_count is not None else len(selected)
    average_risk = sum(option.risk_score for option in selected) / divisor if divisor else 0.0
    capacity = sum(option.capacity_delta for option in selected)
    counts = Counter(option.action for option in selected)
    objective = expected_gm - risk_penalty * average_risk
    return NetworkPlanCandidate(
        actions=tuple(selected),
        objective_value=objective,
        expected_gross_margin=expected_gm,
        budget_usage=budget,
        average_risk=average_risk,
        capacity_delta=capacity,
        action_counts=dict(counts),
        binding_constraints=_binding_constraints(
            budget=budget,
            expected_gm=expected_gm,
            average_risk=average_risk,
            capacity=capacity,
            counts=counts,
            constraints=constraints,
            selected=selected,
        ),
        modelled_constraint_classes=constraints.modelled_classes(),
        unmodelled_constraint_classes=constraints.unmodelled_classes(),
    )


def _solve_scip_reference_mip(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    exact_int_limit: int | None = None,
) -> tuple[str, tuple[ActionOption, ...] | None]:
    """Solve the NetPlan MILP with SCIP using exact scaled integer hard constraints."""
    solver = _pywraplp().Solver.CreateSolver("SCIP")
    if not solver:
        return "unavailable", None

    solver.SetTimeLimit(10_000)
    solver.SetSolverSpecificParametersAsString("limits/gap = 0.0\n")

    x: dict[str, list[Any]] = {}
    for entity_id, options in options_by_entity.items():
        x[entity_id] = []
        for j, _option in enumerate(options):
            x[entity_id].append(solver.BoolVar(f"x_{entity_id}_{j}"))

    entity_groups = _entity_period_groups(options_by_entity)
    slot_count = _decision_slot_count(options_by_entity)

    def _scaled_terms(
        members: Sequence[tuple[Any, float]],
        rhs_value: float,
    ) -> tuple[list[int], int] | None:
        try:
            *coeffs, integer_rhs = _scaled_integer_values(
                [*(val for _var, val in members), rhs_value]
            )
        except ValueError:
            if exact_int_limit is not None:
                return None
            raise
        if exact_int_limit is not None and (
            sum(abs(c) for c in coeffs) >= exact_int_limit
            or abs(integer_rhs) >= exact_int_limit
        ):
            return None
        return coeffs, integer_rhs

    # 1. Per-period selection with terminal EXIT state continuity.
    for entity_id, period_groups in entity_groups.items():
        for period_idx, (_period_key, members) in enumerate(period_groups):
            prior_exits = [
                x[entity_id][j]
                for prev_idx in range(period_idx)
                for j, opt in period_groups[prev_idx][1]
                if opt.action is NetworkAction.EXIT
            ]
            solver.Add(sum(x[entity_id][j] for j, _ in members) + sum(prior_exits) == 1)

        open_vars = [
            x[entity_id][j]
            for _p, members in period_groups
            for j, opt in members
            if opt.action is NetworkAction.OPEN
        ]
        if len(open_vars) > 1:
            solver.Add(sum(open_vars) <= 1)
        if _is_candidate_entity_options(options_by_entity[entity_id]):
            for period_idx, (_period_key, members) in enumerate(period_groups):
                post_open_vars = [
                    x[entity_id][j]
                    for j, opt in members
                    if opt.action in {NetworkAction.IMPROVE, NetworkAction.MOVE, NetworkAction.EXIT}
                ]
                if post_open_vars:
                    prior_open_vars = [
                        x[entity_id][j]
                        for prev_idx in range(period_idx)
                        for j, opt in period_groups[prev_idx][1]
                        if opt.action is NetworkAction.OPEN
                    ]
                    solver.Add(sum(post_open_vars) <= sum(prior_open_vars))

    # 2. Budget & per-period budget constraints (exact scaled integer coefficients)
    for period_key, ceiling in (
        (None, constraints.max_budget),
        *constraints.max_budget_by_period.items(),
    ):
        members = [
            (x[entity_id][j], _effective_budget_cost(option, constraints))
            for entity_id, options in options_by_entity.items()
            for j, option in enumerate(options)
            if period_key is None or _normalized_period_key(option.period_key) == period_key
        ]
        scaled = _scaled_terms(members, ceiling)
        if scaled is None:
            return "unproven", None
        costs, integer_ceiling = scaled
        solver.Add(
            sum(var * float(cost) for (var, _val), cost in zip(members, costs, strict=True))
            <= float(integer_ceiling)
        )

    # 2b. Lease admissibility hard constraints (ODP-FR-NET-002 / D18)
    if constraints.lease_constraint_active:
        for entity_id, options in options_by_entity.items():
            for j, option in enumerate(options):
                if not _option_is_lease_admissible(option, constraints):
                    solver.Add(x[entity_id][j] == 0)

    # 2c. Destination site single-occupancy mutual exclusion
    for _site_id, members in _destination_site_option_groups(options_by_entity).items():
        solver.Add(sum(x[entity_id][j] for entity_id, j in members) <= 1)

    # 3. Min expected gross margin
    if constraints.min_expected_gross_margin is not None:
        members = [
            (x[entity_id][j], float(option.expected_gross_margin))
            for entity_id, options in options_by_entity.items()
            for j, option in enumerate(options)
        ]
        scaled = _scaled_terms(members, constraints.min_expected_gross_margin)
        if scaled is None:
            return "unproven", None
        margins, integer_floor = scaled
        solver.Add(
            sum(var * float(margin) for (var, _val), margin in zip(members, margins, strict=True))
            >= float(integer_floor)
        )

    # 4. Min capacity delta
    if constraints.min_capacity_delta is not None:
        cap_coeffs = [
            abs(int(option.capacity_delta))
            for options in options_by_entity.values()
            for option in options
        ]
        if exact_int_limit is not None and (
            sum(cap_coeffs) >= exact_int_limit
            or abs(int(constraints.min_capacity_delta)) >= exact_int_limit
        ):
            return "unproven", None
        solver.Add(
            sum(
                x[entity_id][j] * option.capacity_delta
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
            )
            >= constraints.min_capacity_delta
        )

    # 5. Max average risk
    N = slot_count
    if constraints.max_average_risk is not None:
        solver.Add(
            sum(
                x[entity_id][j] * option.risk_score
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
            )
            <= constraints.max_average_risk * N
        )

    # 6. Shared delivery resources (ODP-FR-NET-002)
    for attribute, cap, label, period_caps in (
        (
            "construction_days",
            constraints.max_construction_days,
            "max_construction_days",
            constraints.max_construction_days_by_period,
        ),
        (
            "equipment_units",
            constraints.max_equipment_units,
            "max_equipment_units",
            constraints.max_equipment_units_by_period,
        ),
        (
            "labour_headcount",
            constraints.max_labour_headcount,
            "max_labour_headcount",
            constraints.max_labour_headcount_by_period,
        ),
    ):
        if cap is not None:
            _require_declared_resource(options_by_entity, attribute, label)
        for period_key, ceiling in ((None, cap), *period_caps.items()):
            if ceiling is None:
                continue
            members = [
                (x[entity_id][j], float(getattr(option, attribute)))
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
                if period_key is None or _normalized_period_key(option.period_key) == period_key
            ]
            scaled = _scaled_terms(members, ceiling)
            if scaled is None:
                return "unproven", None
            costs, integer_ceiling = scaled
            solver.Add(
                sum(var * float(cost) for (var, _val), cost in zip(members, costs, strict=True))
                <= float(integer_ceiling)
            )

    # 7. Coverage floor
    if constraints.min_coverage_delta is not None:
        _require_declared_resource(options_by_entity, "coverage_delta", "min_coverage_delta")
        members = [
            (x[entity_id][j], float(option.coverage_delta))
            for entity_id, options in options_by_entity.items()
            for j, option in enumerate(options)
        ]
        scaled = _scaled_terms(members, constraints.min_coverage_delta)
        if scaled is None:
            return "unproven", None
        deltas, integer_floor = scaled
        solver.Add(
            sum(var * float(delta) for (var, _val), delta in zip(members, deltas, strict=True))
            >= float(integer_floor)
        )

    # 8. Dilution: cap openings per catchment.
    if constraints.max_open_per_dilution_zone is not None:
        _require_open_options_declare_zone(options_by_entity)
        zones = {
            option.dilution_zone_id
            for options in options_by_entity.values()
            for option in options
            if option.action is NetworkAction.OPEN
        }
        for zone in sorted(zones):
            solver.Add(
                sum(
                    x[entity_id][j]
                    for entity_id, options in options_by_entity.items()
                    for j, option in enumerate(options)
                    if option.action is NetworkAction.OPEN
                    and option.dilution_zone_id == zone
                )
                <= constraints.max_open_per_dilution_zone
            )

    # 9. Action count constraints
    for action, minimum in constraints.min_action_counts.items():
        solver.Add(
            sum(
                x[entity_id][j]
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
                if option.action == action
            )
            >= minimum
        )

    for action, maximum in constraints.max_action_counts.items():
        solver.Add(
            sum(
                x[entity_id][j]
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
                if option.action == action
            )
            <= maximum
        )

    # Objective
    objective = solver.Objective()
    for entity_id, options in options_by_entity.items():
        for j, option in enumerate(options):
            coef = option.expected_gross_margin - (risk_penalty * option.risk_score / N)
            objective.SetCoefficient(x[entity_id][j], coef)
    objective.SetMaximization()

    status = solver.Solve()
    if status == _pywraplp().Solver.INFEASIBLE:
        return "infeasible", None
    if status not in (_pywraplp().Solver.OPTIMAL, _pywraplp().Solver.FEASIBLE):
        return "unproven", None

    selected = tuple(
        sorted(
            (
                option
                for entity_id, options in options_by_entity.items()
                for j, option in enumerate(options)
                if x[entity_id][j].solution_value() > 0.5
            ),
            key=lambda option: (option.entity_id, _period_sort_key(option.period_key)),
        )
    )
    return (
        "optimal" if status == _pywraplp().Solver.OPTIMAL else "feasible",
        selected,
    )


def _solve_network_plan_impl(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float = 100_000.0,
    alternative_limit: int = 3,
) -> NetworkPlanSolveResult:
    if alternative_limit < 0:
        raise ValueError("alternative_limit must be non-negative")
    _validate_option_domain(options_by_entity)
    _require_sequencing_inputs(options_by_entity, constraints)
    if constraints.lease_constraint_active:
        _require_lease_admissibility(options_by_entity)

    # Handle empty/missing inputs
    if not options_by_entity or any(not options for options in options_by_entity.values()):
        return NetworkPlanSolveResult(
            modelled_constraint_classes=constraints.modelled_classes(),
            unmodelled_constraint_classes=constraints.unmodelled_classes(),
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
            diagnostics=tuple(diagnose_infeasible(options_by_entity, constraints)),
        )

    scip_status, _scip_selected = _solve_scip_reference_mip(
        options_by_entity=options_by_entity,
        constraints=constraints,
        risk_penalty=risk_penalty,
    )
    if scip_status == "unavailable":
        # Fallback to exhaustive if SCIP is not available
        candidates = build_feasible_candidates(
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
        )
        if not candidates:
            return NetworkPlanSolveResult(
                modelled_constraint_classes=constraints.modelled_classes(),
                unmodelled_constraint_classes=constraints.unmodelled_classes(),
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
                diagnostics=tuple(diagnose_infeasible(options_by_entity, constraints)),
            )
        ordered = _rank_feasible_candidates(candidates)
        best = ordered[0]
        alternatives = tuple(
            candidate
            for candidate in ordered[1:]
            if candidate.action_signature != best.action_signature
        )[:alternative_limit]
        return NetworkPlanSolveResult(
            modelled_constraint_classes=constraints.modelled_classes(),
            unmodelled_constraint_classes=constraints.unmodelled_classes(),
            solver_status=STATUS_OPTIMAL,
            objective_value=best.objective_value,
            selected_actions=best.actions,
            expected_gross_margin=best.expected_gross_margin,
            budget_usage=best.budget_usage,
            average_risk=best.average_risk,
            capacity_delta=best.capacity_delta,
            action_counts=best.action_counts,
            binding_constraints=best.binding_constraints,
            alternatives=alternatives,
        )

    if scip_status not in {"optimal", "feasible"}:
        return NetworkPlanSolveResult(
            modelled_constraint_classes=constraints.modelled_classes(),
            unmodelled_constraint_classes=constraints.unmodelled_classes(),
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
            diagnostics=tuple(diagnose_infeasible(options_by_entity, constraints)),
        )

    # The backend solve proves runtime compatibility, while the independently
    # enumerated set is authoritative for exact hard constraints, optimality,
    # and deterministic alternative content. Backend numeric tolerances must
    # never admit a raw constraint violation into the public result.
    ranked_candidates = _rank_feasible_candidates(
        build_feasible_candidates(
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
        )
    )
    if not ranked_candidates:
        return NetworkPlanSolveResult(
            modelled_constraint_classes=constraints.modelled_classes(),
            unmodelled_constraint_classes=constraints.unmodelled_classes(),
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
            diagnostics=tuple(diagnose_infeasible(options_by_entity, constraints)),
        )
    best_candidate = ranked_candidates[0]
    alternatives = [
        candidate
        for candidate in ranked_candidates
        if candidate.action_signature != best_candidate.action_signature
    ][:alternative_limit]

    return NetworkPlanSolveResult(
        modelled_constraint_classes=constraints.modelled_classes(),
        unmodelled_constraint_classes=constraints.unmodelled_classes(),
        solver_status=STATUS_OPTIMAL,
        objective_value=best_candidate.objective_value,
        selected_actions=best_candidate.actions,
        expected_gross_margin=best_candidate.expected_gross_margin,
        budget_usage=best_candidate.budget_usage,
        average_risk=best_candidate.average_risk,
        capacity_delta=best_candidate.capacity_delta,
        action_counts=best_candidate.action_counts,
        binding_constraints=best_candidate.binding_constraints,
        alternatives=tuple(alternatives),
    )


def build_feasible_candidates(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float,
) -> list[NetworkPlanCandidate]:
    _validate_option_domain(options_by_entity)
    _require_sequencing_inputs(options_by_entity, constraints)
    if not options_by_entity or any(not options for options in options_by_entity.values()):
        return []

    filtered = _filter_options_for_search(options_by_entity, constraints)
    if any(not options for options in filtered.values()):
        return []

    candidates: list[NetworkPlanCandidate] = []
    entities = sorted(options_by_entity)
    slot_count = _decision_slot_count(options_by_entity)
    trajectories_by_entity: list[list[tuple[ActionOption, ...]]] = []
    combinations = 1
    for entity in entities:
        trajs = _entity_trajectories(
            filtered[entity],
            full_options=options_by_entity[entity],
            max_trajectories=MAX_INDEPENDENT_DECISION_COMBINATIONS,
        )
        if not trajs:
            return []
        combinations *= len(trajs)
        if combinations > MAX_INDEPENDENT_DECISION_COMBINATIONS:
            raise _IndependentSearchLimit(
                "independent NetPlan search exceeds "
                f"{MAX_INDEPENDENT_DECISION_COMBINATIONS} decision combinations; "
                "reduce scenario size for exhaustive verification"
            )
        trajectories_by_entity.append(trajs)
    for chosen_trajs in product(*trajectories_by_entity):
        selected = tuple(option for traj in chosen_trajs for option in traj)
        candidate = _candidate(
            selected,
            constraints=constraints,
            risk_penalty=risk_penalty,
            decision_slot_count=slot_count,
        )
        if _is_feasible(candidate, constraints, options_by_entity=options_by_entity):
            candidates.append(candidate)
    return candidates


def _rank_feasible_candidates(
    candidates: list[NetworkPlanCandidate],
) -> list[NetworkPlanCandidate]:
    """Return one deterministic ordering for independently enumerated plans."""
    return sorted(
        candidates,
        key=lambda item: (
            -item.objective_value,
            -item.expected_gross_margin,
            item.budget_usage,
            item.average_risk,
            item.action_signature,
        ),
    )


def diagnose_infeasible(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
) -> list[InfeasibilityDiagnosis]:
    diagnostics: list[InfeasibilityDiagnosis] = []
    missing = tuple(sorted(entity for entity, options in options_by_entity.items() if not options))
    if missing:
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="entity_action_domain",
                affected_stores=missing,
                required_relaxation="provide at least one admissible action for each planning entity",
                business_impact="solver cannot produce a complete quarter action list",
                suggested_action="repair scenario inputs or remove blocked entities from this run",
            )
        )

    all_options = [option for options in options_by_entity.values() for option in options]
    if not all_options:
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="empty_scenario",
                affected_stores=(),
                required_relaxation="add candidate sites or existing stores",
                business_impact="no network decision can be evaluated",
                suggested_action="rebuild the scenario from network_plan_view inputs",
            )
        )
        return diagnostics

    admissible_by_entity = {
        entity: tuple(
            option
            for option in options
            if _option_is_lease_admissible(option, constraints)
        )
        for entity, options in options_by_entity.items()
    }
    is_multiperiod = _is_multiperiod_domain(options_by_entity)
    lease_blocked_entities: list[str] = []
    if constraints.lease_constraint_active:
        for entity, options in sorted(options_by_entity.items()):
            if not options:
                continue
            if not admissible_by_entity[entity]:
                lease_blocked_entities.append(entity)
            elif is_multiperiod and not _entity_has_valid_trajectory(
                admissible_by_entity[entity], full_options=options
            ):
                lease_blocked_entities.append(entity)
        lease_blocked = tuple(lease_blocked_entities)
        if lease_blocked:
            statuses = sorted(
                {
                    option.lease_admissibility.status.value
                    for entity in lease_blocked
                    for option in options_by_entity[entity]
                    if option.lease_admissibility is not None
                }
            )
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="DIAG_LEASE_INADMISSIBLE",
                    affected_stores=lease_blocked,
                    required_relaxation=(
                        "supply valid measured lease contract data or an admissible action "
                        f"for blocked entities (statuses: {', '.join(statuses) or 'UNMEASURED'})"
                    ),
                    business_impact=(
                        "lease hard-constraint admissibility rejected every option for one or more entities"
                    ),
                    suggested_action=(
                        "verify store lease contracts, candidate signing/availability windows, "
                        "or landlord consent before re-solving"
                    ),
                )
            )

    eval_options_by_entity = (
        admissible_by_entity if constraints.lease_constraint_active else options_by_entity
    )
    if is_multiperiod:
        continuity_blocked = tuple(
            sorted(
                entity
                for entity, options in options_by_entity.items()
                if options
                and eval_options_by_entity[entity]
                and entity not in lease_blocked_entities
                and not _entity_has_valid_trajectory(
                    eval_options_by_entity[entity], full_options=options
                )
            )
        )
        if continuity_blocked:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="multiperiod_state_continuity",
                    affected_stores=continuity_blocked,
                    required_relaxation=(
                        "provide at least one continuous period-by-period action trajectory per entity"
                    ),
                    business_impact=(
                        "no valid multi-period state trajectory exists without re-entering after EXIT or acting before OPEN"
                    ),
                    suggested_action=(
                        "repair period_key action options so each active period has a valid continuous action"
                    ),
                )
            )

    # Destination site mutual-exclusion conflict checks
    forced_site_entities: defaultdict[str, list[str]] = defaultdict(list)
    for entity_id, options in sorted(eval_options_by_entity.items()):
        if not options:
            continue
        sites = {_occupied_destination_site_id(option) for option in options}
        if len(sites) == 1:
            sole_site = next(iter(sites))
            if sole_site is not None:
                forced_site_entities[sole_site].append(entity_id)
    for site_id, entities in sorted(forced_site_entities.items()):
        if len(entities) > 1:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="destination_site_exclusivity",
                    affected_stores=tuple(sorted(entities)),
                    required_relaxation=(
                        f"assign at most one OPEN or MOVE action to destination site {site_id}"
                    ),
                    business_impact=(
                        f"multiple entities are forced to occupy physical destination site {site_id}"
                    ),
                    suggested_action=(
                        "allow deferring candidate OPEN or assign distinct destination sites for MOVE"
                    ),
                )
            )

    if is_multiperiod:
        min_budget = _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: _effective_budget_cost(option, constraints),
            take_max=False,
        )
        min_base_budget = _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: _base_budget_cost(option, constraints),
            take_max=False,
        )
        affected_budget_entities = tuple(
            sorted(e for e, opts in eval_options_by_entity.items() if opts)
        )
    else:
        cheapest_by_entity = [
            min(options, key=lambda option: _effective_budget_cost(option, constraints))
            for options in eval_options_by_entity.values()
            if options
        ]
        cheapest_base_by_entity = [
            min(options, key=lambda option: _base_budget_cost(option, constraints))
            for options in eval_options_by_entity.values()
            if options
        ]
        min_budget = _decimal_sum(
            [_effective_budget_cost(option, constraints) for option in cheapest_by_entity]
        )
        min_base_budget = _decimal_sum(
            [_base_budget_cost(option, constraints) for option in cheapest_base_by_entity]
        )
        affected_budget_entities = tuple(
            sorted(option.entity_id for option in cheapest_by_entity)
        )
    try:
        (
            min_required_budget,
            min_required_base_budget,
            required_actions_site_conflict,
        ) = _min_budget_floors_with_required_action_counts(
            eval_options_by_entity, constraints, full_options_by_entity=options_by_entity
        )
    except _IndependentSearchLimit as exc:
        min_required_budget = min_required_base_budget = None
        required_actions_site_conflict = False
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="diagnostic_search_limit",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=str(exc),
                business_impact=(
                    "required-action budget and destination-conflict diagnosis is incomplete; "
                    "this is not a proof of a business constraint violation"
                ),
                suggested_action="reduce scenario size to obtain exhaustive required-action diagnostics",
            )
        )
    if required_actions_site_conflict:
        contested_entities = sorted(
            {
                entity_id
                for members in _destination_site_option_groups(eval_options_by_entity).values()
                for entity_id, _index in members
            }
        )
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="destination_site_exclusivity",
                affected_stores=tuple(contested_entities or sorted(options_by_entity)),
                required_relaxation=(
                    "relax min_action_counts or provide distinct destination sites so OPEN/MOVE do not collide"
                ),
                business_impact=(
                    "required OPEN/MOVE counts can only be met by double-occupying the same destination site"
                ),
                suggested_action=(
                    "add another candidate site, remap MOVE destination, or relax min_action_counts"
                ),
            )
        )
    budget_floor = min_required_budget if min_required_budget is not None else min_budget
    base_budget_floor = (
        min_required_base_budget
        if min_required_base_budget is not None
        else min_base_budget
    )
    max_budget_dec = _decimal_value(constraints.max_budget)
    if affected_budget_entities and budget_floor > max_budget_dec:
        lease_penalty_triggered = (
            constraints.lease_constraint_active
            and base_budget_floor <= max_budget_dec < budget_floor
        )
        if lease_penalty_triggered:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY",
                    affected_stores=affected_budget_entities,
                    required_relaxation=(
                        f"increase budget by at least {round(float(budget_floor - max_budget_dec), 4)} "
                        "to cover measured lease penalties, restoration, or deposits"
                    ),
                    business_impact=(
                        "measured lease termination penalties, restoration costs, or candidate deposits "
                        "exceed the available budget ceiling"
                    ),
                    suggested_action=(
                        "raise scenario max_budget, defer high-penalty EXIT/MOVE actions, "
                        "or negotiate lower lease exit/deposit terms"
                    ),
                )
            )
        else:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="max_budget",
                    affected_stores=affected_budget_entities,
                    required_relaxation=(
                        f"increase budget by at least {round(float(budget_floor - max_budget_dec), 4)}"
                    ),
                    business_impact="every complete action portfolio exceeds the budget ceiling",
                    suggested_action="raise scenario budget or allow lower-cost KEEP/EXIT actions",
                )
            )

    for label, cap_map, metric in (
        (
            "max_budget_by_period",
            constraints.max_budget_by_period,
            lambda option: _effective_budget_cost(option, constraints),
        ),
        (
            "max_construction_days_by_period",
            constraints.max_construction_days_by_period,
            lambda option: float(option.construction_days or 0.0),
        ),
        (
            "max_equipment_units_by_period",
            constraints.max_equipment_units_by_period,
            lambda option: float(option.equipment_units or 0.0),
        ),
        (
            "max_labour_headcount_by_period",
            constraints.max_labour_headcount_by_period,
            lambda option: float(option.labour_headcount or 0.0),
        ),
    ):
        for period_key, period_cap in sorted(cap_map.items()):
            period_min = _sum_period_min_floor(
                eval_options_by_entity,
                options_by_entity,
                period_key=period_key,
                metric=metric,
            )
            period_cap_dec = _decimal_value(period_cap)
            if period_min > period_cap_dec:
                diagnostics.append(
                    InfeasibilityDiagnosis(
                        violated_constraint=f"{label}.{period_key}",
                        affected_stores=tuple(sorted(options_by_entity)),
                        required_relaxation=(
                            f"increase {label} for {period_key} by at least {round(float(period_min - period_cap_dec), 4)}"
                        ),
                        business_impact=(
                            f"minimum feasible resource consumption in {period_key} exceeds {label}"
                        ),
                        suggested_action=(
                            f"raise {label} for {period_key} or defer resource-intensive actions to another period"
                        ),
                    )
                )

    for attribute, cap, label in (
        ("construction_days", constraints.max_construction_days, "max_construction_days"),
        ("equipment_units", constraints.max_equipment_units, "max_equipment_units"),
        ("labour_headcount", constraints.max_labour_headcount, "max_labour_headcount"),
    ):
        if cap is None:
            continue
        if any(
            getattr(option, attribute) is None
            for options in eval_options_by_entity.values()
            for option in options
        ):
            continue
        min_resource = (
            _sum_trajectory_bound(
                eval_options_by_entity,
                options_by_entity,
                metric=lambda option, attr=attribute: float(getattr(option, attr)),
                take_max=False,
            )
            if is_multiperiod
            else _min_sum_metric(
                eval_options_by_entity,
                lambda option, attr=attribute: float(getattr(option, attr)),
            )
        )
        cap_dec = _decimal_value(cap)
        if min_resource > cap_dec:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint=label,
                    affected_stores=tuple(sorted(options_by_entity)),
                    required_relaxation=f"increase {label} by at least {round(float(min_resource - cap_dec), 4)}",
                    business_impact=f"every complete portfolio exceeds {label}",
                    suggested_action=f"raise {label} or choose lower-consumption actions",
                )
            )

    if constraints.min_coverage_delta is not None and not any(
        option.coverage_delta is None
        for options in eval_options_by_entity.values()
        for option in options
    ):
        max_cov = (
            _sum_trajectory_bound(
                eval_options_by_entity,
                options_by_entity,
                metric=lambda option: float(option.coverage_delta or 0.0),
                take_max=True,
            )
            if is_multiperiod
            else _max_metric(eval_options_by_entity, lambda option: float(option.coverage_delta or 0.0))
        )
        min_cov_dec = _decimal_value(constraints.min_coverage_delta)
        if max_cov < min_cov_dec:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="min_coverage_delta",
                    affected_stores=tuple(sorted(options_by_entity)),
                    required_relaxation=f"lower min_coverage_delta by at least {round(float(min_cov_dec - max_cov), 4)}",
                    business_impact="best-case portfolio cannot meet the network coverage floor",
                    suggested_action="avoid EXIT actions or lower min_coverage_delta",
                )
            )

    max_gm = (
        _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: option.expected_gross_margin,
            take_max=True,
        )
        if is_multiperiod
        else _max_metric(eval_options_by_entity, lambda option: option.expected_gross_margin)
    )
    if (
        constraints.min_expected_gross_margin is not None
        and max_gm < _decimal_value(constraints.min_expected_gross_margin)
    ):
        min_gm_dec = _decimal_value(constraints.min_expected_gross_margin)
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="min_expected_gross_margin",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=f"lower GM floor by at least {round(float(min_gm_dec - max_gm), 4)}",
                business_impact="best-case portfolio cannot reach the required network gross margin",
                suggested_action="add higher-quality open/improve candidates or lower the GM floor",
            )
        )

    max_capacity = int(
        _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: float(option.capacity_delta),
            take_max=True,
        )
        if is_multiperiod
        else _max_metric(eval_options_by_entity, lambda option: option.capacity_delta)
    )
    if constraints.min_capacity_delta is not None and max_capacity < constraints.min_capacity_delta:
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="min_capacity_delta",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=f"lower capacity target by at least {constraints.min_capacity_delta - max_capacity}",
                business_impact="planned footprint cannot create the required capacity",
                suggested_action="add OPEN/MOVE candidates or reduce the capacity target",
            )
        )

    slot_count = _decision_slot_count(options_by_entity)
    min_risk = (
        (
            float(
                _sum_trajectory_bound(
                    eval_options_by_entity,
                    options_by_entity,
                    metric=lambda option: option.risk_score,
                    take_max=False,
                )
            )
            / slot_count
            if slot_count
            else 0.0
        )
        if is_multiperiod
        else _min_metric(eval_options_by_entity, lambda option: option.risk_score)
    )
    if constraints.max_average_risk is not None and min_risk > constraints.max_average_risk:
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="max_average_risk",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=f"raise risk ceiling by at least {round(min_risk - constraints.max_average_risk, 4)}",
                business_impact="every complete action portfolio exceeds the average risk threshold",
                suggested_action="increase max_average_risk or add lower-risk action options",
            )
        )

    for action, minimum in constraints.min_action_counts.items():
        available = (
            int(
                _sum_trajectory_bound(
                    eval_options_by_entity,
                    options_by_entity,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=True,
                )
            )
            if is_multiperiod
            else sum(
                1
                for options in eval_options_by_entity.values()
                if any(o.action is action for o in options)
            )
        )
        if available < minimum:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint=f"min_action_counts.{action.value}",
                    affected_stores=tuple(sorted(options_by_entity)),
                    required_relaxation=f"lower required {action.value} count by {minimum - available}",
                    business_impact=f"not enough entities can take {action.value}",
                    suggested_action="add eligible entities or relax the action-count policy",
                )
            )

    for action, maximum in constraints.max_action_counts.items():
        forced = (
            int(
                _sum_trajectory_bound(
                    eval_options_by_entity,
                    options_by_entity,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=False,
                )
            )
            if is_multiperiod
            else sum(
                1
                for options in eval_options_by_entity.values()
                if options and all(o.action is action for o in options)
            )
        )
        if forced > maximum:
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint=f"max_action_counts.{action.value}",
                    affected_stores=tuple(sorted(options_by_entity)),
                    required_relaxation=f"increase allowed {action.value} count by {forced - maximum}",
                    business_impact=f"more entities are constrained to {action.value} than the maximum allowed",
                    suggested_action=f"allow alternative actions for constrained entities or raise max {action.value} count",
                )
            )

    return diagnostics or [
        InfeasibilityDiagnosis(
            violated_constraint="combined_constraints",
            affected_stores=tuple(sorted(options_by_entity)),
            required_relaxation="relax at least one hard constraint",
            business_impact="constraints are individually plausible but jointly infeasible",
            suggested_action="inspect budget, risk, GM, capacity, and action-count limits together",
        )
    ]


def _candidate(
    selected: tuple[ActionOption, ...],
    *,
    constraints: NetPlanConstraints,
    risk_penalty: float,
    decision_slot_count: int | None = None,
) -> NetworkPlanCandidate:
    expected_gm = float(_decimal_sum([option.expected_gross_margin for option in selected]))
    budget = float(_decimal_sum([_effective_budget_cost(option, constraints) for option in selected]))
    divisor = decision_slot_count if decision_slot_count is not None else len(selected)
    average_risk = sum(option.risk_score for option in selected) / divisor if divisor else 0.0
    capacity = sum(option.capacity_delta for option in selected)
    counts = Counter(option.action for option in selected)
    objective = expected_gm - risk_penalty * average_risk
    return NetworkPlanCandidate(
        actions=selected,
        objective_value=objective,
        expected_gross_margin=expected_gm,
        budget_usage=budget,
        average_risk=average_risk,
        capacity_delta=capacity,
        action_counts=dict(counts),
        binding_constraints=_binding_constraints(
            budget=budget,
            expected_gm=expected_gm,
            average_risk=average_risk,
            capacity=capacity,
            counts=counts,
            constraints=constraints,
            selected=selected,
        ),
        modelled_constraint_classes=constraints.modelled_classes(),
        unmodelled_constraint_classes=constraints.unmodelled_classes(),
    )


def _is_feasible(
    candidate: NetworkPlanCandidate,
    constraints: NetPlanConstraints,
    *,
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
) -> bool:
    if constraints.lease_constraint_active:
        if any(
            not _option_is_lease_admissible(action_option, constraints)
            for action_option in candidate.actions
        ):
            return False
    if _has_state_continuity_violation(candidate.actions, options_by_entity):
        return False
    if _has_destination_site_conflict(candidate.actions):
        return False
    if _decimal_exceeds_cap(
        [_effective_budget_cost(action_option, constraints) for action_option in candidate.actions],
        constraints.max_budget,
    ):
        return False
    for period_key, cap in constraints.max_budget_by_period.items():
        if _decimal_exceeds_cap(
            [
                _effective_budget_cost(action_option, constraints)
                for action_option in candidate.actions
                if _normalized_period_key(action_option.period_key) == period_key
            ],
            cap,
        ):
            return False
    if (
        constraints.min_expected_gross_margin is not None
        and _decimal_below_floor(
            [action_option.expected_gross_margin for action_option in candidate.actions],
            constraints.min_expected_gross_margin,
        )
    ):
        return False
    if (
        constraints.min_capacity_delta is not None
        and candidate.capacity_delta < constraints.min_capacity_delta
    ):
        return False
    if (
        constraints.max_average_risk is not None
        and candidate.average_risk > constraints.max_average_risk
    ):
        return False
    for action, minimum in constraints.min_action_counts.items():
        if candidate.action_counts.get(action, 0) < minimum:
            return False
    for action, maximum in constraints.max_action_counts.items():
        if candidate.action_counts.get(action, 0) > maximum:
            return False
    # Enumerated alternatives are offered to a human as plans they could adopt,
    # so they must clear the same resource caps as the optimum. An alternative
    # that breaches construction capacity is not an alternative.
    for attribute, cap, period_caps in (
        ("construction_days", constraints.max_construction_days, constraints.max_construction_days_by_period),
        ("equipment_units", constraints.max_equipment_units, constraints.max_equipment_units_by_period),
        ("labour_headcount", constraints.max_labour_headcount, constraints.max_labour_headcount_by_period),
    ):
        if cap is not None:
            values = [getattr(option, attribute) for option in candidate.actions]
            if any(value is None for value in values):
                return False
            *costs, ceiling = _scaled_integer_values([*values, cap])
            if sum(costs) > ceiling:
                return False
        for period_key, period_cap in period_caps.items():
            values = [
                getattr(option, attribute) for option in candidate.actions
                if _normalized_period_key(option.period_key) == period_key
            ]
            if any(value is None for value in values):
                return False
            *costs, ceiling = _scaled_integer_values([*values, period_cap])
            if sum(costs) > ceiling:
                return False
    if constraints.min_coverage_delta is not None:
        coverage_values: list[float] = []
        for action_option in candidate.actions:
            if action_option.coverage_delta is None:
                return False
            coverage_values.append(float(action_option.coverage_delta))
        if _decimal_below_floor(coverage_values, constraints.min_coverage_delta):
            return False
    if constraints.max_open_per_dilution_zone is not None:
        if any(
            action_option.action is NetworkAction.OPEN and not action_option.dilution_zone_id
            for action_option in candidate.actions
        ):
            # An opening in no catchment is bound by no cap, so a candidate
            # carrying one cannot be offered as an alternative that respects it.
            return False
        per_zone: Counter[str] = Counter(
            action_option.dilution_zone_id
            for action_option in candidate.actions
            if action_option.action is NetworkAction.OPEN
        )
        if any(count > constraints.max_open_per_dilution_zone for count in per_zone.values()):
            return False
    return True


def _binding_constraints(
    *,
    budget: float,
    expected_gm: float,
    average_risk: float,
    capacity: int,
    counts: Counter[NetworkAction],
    constraints: NetPlanConstraints,
    selected: Sequence[ActionOption] = (),
) -> tuple[str, ...]:
    bindings: list[str] = []
    if _near(budget, constraints.max_budget):
        bindings.append("max_budget")
    for period_key, period_cap in constraints.max_budget_by_period.items():
        period_budget = float(
            _decimal_sum(
                [
                    _effective_budget_cost(action_option, constraints)
                    for action_option in selected
                    if _normalized_period_key(action_option.period_key) == period_key
                ]
            )
        )
        if _near(period_budget, period_cap):
            bindings.append(f"max_budget_by_period.{period_key}")
    if constraints.min_expected_gross_margin is not None and _near(expected_gm, constraints.min_expected_gross_margin):
        bindings.append("min_expected_gross_margin")
    if constraints.max_average_risk is not None and _near(average_risk, constraints.max_average_risk):
        bindings.append("max_average_risk")
    if constraints.min_capacity_delta is not None and capacity == constraints.min_capacity_delta:
        bindings.append("min_capacity_delta")
    for action, minimum in constraints.min_action_counts.items():
        if counts.get(action, 0) == minimum:
            bindings.append(f"min_action_counts.{action.value}")
    for action, maximum in constraints.max_action_counts.items():
        if counts.get(action, 0) == maximum:
            bindings.append(f"max_action_counts.{action.value}")
    return tuple(bindings)


def compute_solver_problem_hash(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    alternative_limit: int = DEFAULT_ALTERNATIVE_LIMIT,
    model_version: str = "netplan-network-baseline-v1",
) -> str:
    if alternative_limit < 0:
        raise ValueError("alternative_limit must be non-negative")
    _validate_option_domain(options_by_entity)
    payload = {
        "entities": sorted(options_by_entity.keys()),
        "options": {
            k: [opt.to_dict() for opt in options]
            for k, options in sorted(options_by_entity.items())
        },
        "constraints": constraints.to_dict(),
        "risk_penalty": float(risk_penalty),
        "alternative_limit": alternative_limit,
        "model_version": str(model_version),
    }
    return canonical_sha256(payload)


def _validate_option_domain(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
) -> None:
    """Reject action-only identities or inconsistent period_key declarations."""
    has_blank_period = False
    has_non_blank_period = False
    interval_keys: dict[tuple[Any, Any], str] = {}
    for entity_id, options in options_by_entity.items():
        seen_identities: set[tuple[str, NetworkAction]] = set()
        for option in options:
            if option.entity_id != entity_id:
                raise ValueError(
                    f"option entity_id {option.entity_id!r} does not match domain {entity_id!r}"
                )
            if option.period_key != "" and not _normalized_period_key(option.period_key):
                raise ValueError(
                    f"option period_key for {entity_id!r}:{option.action.value!r} cannot be whitespace-only"
                )
            period = _normalized_period_key(option.period_key)
            if period:
                has_non_blank_period = True
                try:
                    interval = parse_planning_horizon(period)
                except ValueError:
                    pass  # Opaque period labels retain the existing lexical contract.
                else:
                    prior_key = interval_keys.setdefault(interval, period)
                    if prior_key != period:
                        raise ValueError(
                            f"period_key aliases {prior_key!r} and {period!r} describe the same interval; "
                            "use one period_key consistently across options and caps"
                        )
            else:
                has_blank_period = True
            identity = (period, option.action)
            if identity in seen_identities:
                if not period:
                    raise ValueError(
                        "duplicate (entity_id, action) option identity: "
                        f"({entity_id!r}, {option.action.value!r})"
                    )
                raise ValueError(
                    "duplicate (entity_id, period_key, action) option identity: "
                    f"({entity_id!r}, {period!r}, {option.action.value!r})"
                )
            seen_identities.add(identity)
    if has_blank_period and has_non_blank_period:
        raise ValueError(
            "mixed blank and non-blank period_key values in scenario options; declare period_key consistently"
        )


def _compute_solver_result_hash(solve_result: NetworkPlanSolveResult) -> str:
    return canonical_sha256(solve_result.to_dict())


def _candidate_fields_match(
    actual: NetworkPlanCandidate,
    expected: NetworkPlanCandidate,
) -> bool:
    return (
        actual.actions == expected.actions
        and actual.objective_value == expected.objective_value
        and actual.expected_gross_margin == expected.expected_gross_margin
        and actual.budget_usage == expected.budget_usage
        and actual.average_risk == expected.average_risk
        and actual.capacity_delta == expected.capacity_delta
        and actual.action_counts == expected.action_counts
        and actual.binding_constraints == expected.binding_constraints
        and actual.modelled_constraint_classes == expected.modelled_constraint_classes
        and actual.unmodelled_constraint_classes == expected.unmodelled_constraint_classes
    )


def _verify_infeasible_invariants(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    expected_solver_version: str,
) -> tuple[str, ...]:
    violations: list[str] = []
    if solve_result.solver_status != STATUS_INFEASIBLE:
        violations.append("solve_status_mismatch")
    if not solve_result.infeasible:
        violations.append("solve_feasibility_flag_mismatch")
    if solve_result.selected_actions:
        violations.append("infeasible_result_has_selected_actions")
    if solve_result.objective_value != 0.0:
        violations.append("solve_objective_mismatch")
    if any(
        (
            solve_result.expected_gross_margin != 0.0,
            solve_result.budget_usage != 0.0,
            solve_result.average_risk != 0.0,
            solve_result.capacity_delta != 0,
            bool(solve_result.action_counts),
            bool(solve_result.binding_constraints),
            bool(solve_result.alternatives),
        )
    ):
        violations.append("infeasible_result_metrics_mismatch")
    if solve_result.solver_version != expected_solver_version:
        violations.append("solver_version_mismatch")
    expected_diagnostics = tuple(diagnose_infeasible(options_by_entity, constraints))
    if solve_result.diagnostics != expected_diagnostics:
        violations.append("infeasibility_diagnosis_mismatch")
    return tuple(violations)


def _verify_feasible_invariants(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    risk_penalty: float,
    expected_solver_version: str,
) -> tuple[list[str], NetworkPlanCandidate | None, int]:
    violations: list[str] = []
    if solve_result.solver_status != STATUS_OPTIMAL:
        violations.append("solve_status_mismatch")
    if solve_result.infeasible:
        violations.append("solve_feasibility_flag_mismatch")
    if solve_result.diagnostics:
        violations.append("feasible_result_has_diagnostics")
    if solve_result.solver_version != expected_solver_version:
        violations.append("solver_version_mismatch")

    selected_slots: dict[tuple[str, str], ActionOption] = {}
    selected_entities: set[str] = set()
    selection_integrity_failed = False
    for selected in solve_result.selected_actions:
        slot_key = (selected.entity_id, _normalized_period_key(selected.period_key))
        if slot_key in selected_slots:
            violations.append("duplicate_selected_entity")
            selection_integrity_failed = True
            continue
        selected_slots[slot_key] = selected
        selected_entities.add(selected.entity_id)
        if selected not in options_by_entity.get(selected.entity_id, ()):
            violations.append("selected_option_not_in_problem")
            selection_integrity_failed = True

    if selected_entities != set(options_by_entity):
        violations.append("unbound_solve_result_domain")
        selection_integrity_failed = True
    if not selection_integrity_failed and _has_state_continuity_violation(
        solve_result.selected_actions, options_by_entity
    ):
        violations.append("selected_actions_continuity_violation")
        selection_integrity_failed = True
    slot_count = _decision_slot_count(options_by_entity)
    if selection_integrity_failed:
        return list(dict.fromkeys(violations)), None, slot_count

    sorted_selected = sorted(
        solve_result.selected_actions,
        key=lambda action: (action.entity_id, _period_sort_key(action.period_key)),
    )
    recomputed = _candidate_from_selected(
        sorted_selected,
        constraints,
        risk_penalty,
        decision_slot_count=slot_count,
    )
    if not _is_feasible(recomputed, constraints, options_by_entity=options_by_entity):
        violations.append("selected_actions_infeasible")
    if solve_result.objective_value != recomputed.objective_value:
        violations.append("solve_objective_mismatch")
    if solve_result.expected_gross_margin != recomputed.expected_gross_margin:
        violations.append("solve_expected_gross_margin_mismatch")
    if solve_result.budget_usage != recomputed.budget_usage:
        violations.append("solve_budget_usage_mismatch")
    if solve_result.average_risk != recomputed.average_risk:
        violations.append("solve_average_risk_mismatch")
    if solve_result.capacity_delta != recomputed.capacity_delta:
        violations.append("solve_capacity_delta_mismatch")
    if solve_result.action_counts != recomputed.action_counts:
        violations.append("solve_action_counts_mismatch")
    if solve_result.binding_constraints != recomputed.binding_constraints:
        violations.append("solve_binding_constraints_mismatch")
    return violations, recomputed, slot_count


def _verify_alternatives_direct(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    risk_penalty: float,
    slot_count: int,
    recomputed: NetworkPlanCandidate,
    expected_alternatives: tuple[NetworkPlanCandidate, ...] | None,
) -> list[str]:
    violations: list[str] = []
    seen_signatures = {recomputed.action_signature}
    for position, alternative in enumerate(solve_result.alternatives):
        alternative_selected = list(alternative.actions)
        alternative_entities = {action.entity_id for action in alternative_selected}
        alternative_slots = {
            (action.entity_id, _normalized_period_key(action.period_key))
            for action in alternative_selected
        }
        if (
            len(alternative_slots) != len(alternative_selected)
            or alternative_entities != set(options_by_entity)
            or _has_state_continuity_violation(alternative_selected, options_by_entity)
        ):
            violations.append("alternative_domain_mismatch")
            continue
        if any(
            action not in options_by_entity.get(action.entity_id, ())
            for action in alternative_selected
        ):
            violations.append("alternative_option_not_in_problem")
            continue
        recomputed_alternative = _candidate_from_selected(
            sorted(
                alternative_selected,
                key=lambda action: (action.entity_id, _period_sort_key(action.period_key)),
            ),
            constraints,
            risk_penalty,
            decision_slot_count=slot_count,
        )
        if not _is_feasible(
            recomputed_alternative, constraints, options_by_entity=options_by_entity
        ):
            violations.append("alternative_infeasible")
        if not _candidate_fields_match(alternative, recomputed_alternative):
            violations.append("alternative_metrics_mismatch")
        if alternative.action_signature in seen_signatures:
            violations.append("duplicate_alternative")
        seen_signatures.add(alternative.action_signature)
        if expected_alternatives is not None and (
            position >= len(expected_alternatives)
            or not _candidate_fields_match(alternative, expected_alternatives[position])
        ):
            violations.append("alternative_content_mismatch")
    return violations


def _verify_solve_result(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    risk_penalty: float,
    alternative_limit: int | None,
    expected_solver_version: str = SOLVER_VERSION,
) -> tuple[tuple[str, ...], NetworkPlanCandidate | None]:
    try:
        feasible_candidates = build_feasible_candidates(
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
        )
    except _IndependentSearchLimit:
        # When verifying an external solver (alternative_limit=None and distinct
        # solver contract), fall back to an independent SCIP MILP optimality proof
        # instead of rejecting valid larger portfolios outright. Still fail
        # closed if SCIP cannot prove optimality/infeasibility within exact bounds.
        if alternative_limit is not None or expected_solver_version == SOLVER_VERSION:
            return ("independent_verification_search_limit",), None
        scip_status, scip_selected = _solve_scip_reference_mip(
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
            exact_int_limit=1 << 50,
        )
        if scip_status in {"unavailable", "unproven", "feasible"}:
            return ("independent_verification_search_limit",), None
        if scip_status == "infeasible":
            if solve_result.infeasible:
                return (
                    _verify_infeasible_invariants(
                        options_by_entity=options_by_entity,
                        constraints=constraints,
                        solve_result=solve_result,
                        expected_solver_version=expected_solver_version,
                    ),
                    None,
                )
            violations, recomputed, slot_count = _verify_feasible_invariants(
                options_by_entity=options_by_entity,
                constraints=constraints,
                solve_result=solve_result,
                risk_penalty=risk_penalty,
                expected_solver_version=expected_solver_version,
            )
            if recomputed is not None and "selected_actions_infeasible" not in violations:
                return ("independent_verification_search_limit",), None
            violations.append("solve_status_mismatch")
            if recomputed is not None:
                violations.extend(
                    _verify_alternatives_direct(
                        options_by_entity=options_by_entity,
                        constraints=constraints,
                        solve_result=solve_result,
                        risk_penalty=risk_penalty,
                        slot_count=slot_count,
                        recomputed=recomputed,
                        expected_alternatives=None,
                    )
                )
            return tuple(dict.fromkeys(violations)), recomputed

        assert scip_selected is not None
        slot_count = _decision_slot_count(options_by_entity)
        scip_candidate = _candidate_from_selected(
            list(scip_selected),
            constraints,
            risk_penalty,
            decision_slot_count=slot_count,
        )
        if _has_state_continuity_violation(scip_selected, options_by_entity) or not _is_feasible(
            scip_candidate, constraints, options_by_entity=options_by_entity
        ):
            return ("independent_verification_search_limit",), None

        violations, recomputed, _slot_count = _verify_feasible_invariants(
            options_by_entity=options_by_entity,
            constraints=constraints,
            solve_result=solve_result,
            risk_penalty=risk_penalty,
            expected_solver_version=expected_solver_version,
        )
        if recomputed is None:
            return tuple(dict.fromkeys(violations)), None
        if scip_candidate.objective_value > recomputed.objective_value + 1e-9:
            violations.append("optimality_claim_mismatch")
        elif scip_candidate.objective_value < recomputed.objective_value - 1e-6:
            return ("independent_verification_search_limit",), None
        violations.extend(
            _verify_alternatives_direct(
                options_by_entity=options_by_entity,
                constraints=constraints,
                solve_result=solve_result,
                risk_penalty=risk_penalty,
                slot_count=slot_count,
                recomputed=recomputed,
                expected_alternatives=None,
            )
        )
        return tuple(dict.fromkeys(violations)), recomputed

    if not feasible_candidates:
        return (
            _verify_infeasible_invariants(
                options_by_entity=options_by_entity,
                constraints=constraints,
                solve_result=solve_result,
                expected_solver_version=expected_solver_version,
            ),
            None,
        )

    violations, recomputed, slot_count = _verify_feasible_invariants(
        options_by_entity=options_by_entity,
        constraints=constraints,
        solve_result=solve_result,
        risk_penalty=risk_penalty,
        expected_solver_version=expected_solver_version,
    )
    if recomputed is None:
        return tuple(dict.fromkeys(violations)), None

    ranked_candidates = _rank_feasible_candidates(feasible_candidates)
    best_objective = ranked_candidates[0].objective_value
    if recomputed.objective_value != best_objective:
        violations.append("optimality_claim_mismatch")

    expected_alternatives: tuple[NetworkPlanCandidate, ...] | None = None
    if alternative_limit is not None:
        expected_alternatives = tuple(
            candidate
            for candidate in ranked_candidates
            if candidate.action_signature != recomputed.action_signature
        )[:alternative_limit]
        if len(solve_result.alternatives) != len(expected_alternatives):
            violations.append("alternative_count_mismatch")

    violations.extend(
        _verify_alternatives_direct(
            options_by_entity=options_by_entity,
            constraints=constraints,
            solve_result=solve_result,
            risk_penalty=risk_penalty,
            slot_count=slot_count,
            recomputed=recomputed,
            expected_alternatives=expected_alternatives,
        )
    )
    return tuple(dict.fromkeys(violations)), recomputed


def validate_network_plan_solve_result(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    risk_penalty: float = 100_000.0,
    alternative_limit: int | None = DEFAULT_ALTERNATIVE_LIMIT,
    expected_solver_version: str = SOLVER_VERSION,
) -> tuple[str, ...]:
    """Independently recompute and validate one persisted solver result.

    ``alternative_limit=None`` is for an external authoritative solver whose
    alternatives are optional rather than an exhaustive library contract. Any
    alternatives it does return are still checked for domain, feasibility,
    metrics, and uniqueness. The default keeps the strict library contract.
    """
    if alternative_limit is not None and alternative_limit < 0:
        raise ValueError("alternative_limit must be non-negative")
    violations, _ = _verify_solve_result(
        options_by_entity=options_by_entity,
        constraints=constraints,
        solve_result=solve_result,
        risk_penalty=risk_penalty,
        alternative_limit=alternative_limit,
        expected_solver_version=expected_solver_version,
    )
    return violations


def compare_solver_against_management_baseline(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    baseline: ManagementBaselineInput,
    risk_penalty: float = 100_000.0,
    alternative_limit: int = DEFAULT_ALTERNATIVE_LIMIT,
    approval_verifier: ManagementApprovalReceiptVerifier | None = None,
) -> ManagementBaselineComparisonReceipt:
    baseline_canonical_hash = baseline.compute_canonical_hash(constraints=constraints, risk_penalty=risk_penalty)
    solver_problem_hash = compute_solver_problem_hash(
        options_by_entity,
        constraints,
        risk_penalty,
        alternative_limit,
    )
    solver_result_hash = _compute_solver_result_hash(solve_result)
    scenario_hash = canonical_sha256(
        {
            "scenario_id": baseline.scenario_id,
            "scope": baseline.scope,
            "release_id": baseline.release_id,
            "policy_version": constraints.policy_version,
        }
    )
    source_snapshot_hash = canonical_sha256(
        {"source_snapshot_ids": sorted(baseline.source_snapshot_ids)}
    )
    actions_domain_hash = canonical_sha256(
        {
            "actions_by_entity": {
                entity_id: action.value
                for entity_id, action in sorted(baseline.actions_by_entity.items())
            }
        }
    )

    def receipt(
        *,
        baseline_feasible: bool,
        baseline_objective_value: float | None,
        solver_objective_value: float,
        objective_gain_over_baseline: float | None,
        superior_or_equal: bool,
        violations: tuple[str, ...],
        approval_verified: bool = False,
        approval_receipt_hash: str = "",
    ) -> ManagementBaselineComparisonReceipt:
        comparison = ManagementBaselineComparisonReceipt(
            baseline_id=baseline.baseline_id,
            baseline_feasible=baseline_feasible,
            baseline_objective_value=baseline_objective_value,
            solver_objective_value=solver_objective_value,
            objective_gain_over_baseline=objective_gain_over_baseline,
            superior_or_equal=superior_or_equal,
            baseline_canonical_hash=baseline_canonical_hash,
            solver_problem_hash=solver_problem_hash,
            solver_result_hash=solver_result_hash,
            scenario_hash=scenario_hash,
            source_snapshot_hash=source_snapshot_hash,
            actions_domain_hash=actions_domain_hash,
            approval_receipt_hash=approval_receipt_hash,
            business_uat_status=(
                BUSINESS_UAT_VERIFIED
                if approval_verified and not violations and superior_or_equal
                else BUSINESS_UAT_UNVERIFIED
            ),
            governance_status=(
                GOVERNED_ENABLED
                if approval_verified and not violations and superior_or_equal
                else GOVERNED_DISABLED
            ),
            approval_verified=approval_verified,
            baseline_constraint_violations=violations,
        )
        hash_payload = comparison.to_dict()
        hash_payload.pop("comparison_output_hash")
        return replace(
            comparison,
            comparison_output_hash=canonical_sha256(hash_payload),
        )

    if approval_verifier is None:
        return receipt(
            baseline_feasible=False,
            baseline_objective_value=None,
            solver_objective_value=solve_result.objective_value,
            objective_gain_over_baseline=None,
            superior_or_equal=False,
            violations=("authoritative_approval_verifier_missing",),
        )

    verification = approval_verifier.verify(
        ManagementApprovalExpectation(
            receipt_id=baseline.approval_receipt_id,
            scenario_id=baseline.scenario_id,
            baseline_id=baseline.baseline_id,
            baseline_name=baseline.baseline_name,
            scope=baseline.scope,
            release_id=baseline.release_id,
            policy_version=constraints.policy_version,
            actions_by_entity=baseline.actions_by_entity,
            source_snapshot_ids=baseline.source_snapshot_ids,
            baseline_content_hash=baseline_canonical_hash,
            solver_problem_hash=solver_problem_hash,
        ),
    )
    approval_receipt_hash = verification.receipt.receipt_hash if verification.receipt else ""
    if (
        verification.receipt is None
        or not verification.authority_attests_receipt(verification.receipt)
    ):
        return receipt(
            baseline_feasible=False,
            baseline_objective_value=None,
            solver_objective_value=solve_result.objective_value,
            objective_gain_over_baseline=None,
            superior_or_equal=False,
            violations=verification.violations
            or ("authority_verification_attestation_missing",),
            approval_receipt_hash=approval_receipt_hash,
        )

    solve_violations, recomputed_solve = _verify_solve_result(
        options_by_entity=options_by_entity,
        constraints=constraints,
        solve_result=solve_result,
        risk_penalty=risk_penalty,
        alternative_limit=alternative_limit,
    )
    if solve_violations or recomputed_solve is None:
        return receipt(
            baseline_feasible=False,
            baseline_objective_value=None,
            solver_objective_value=solve_result.objective_value,
            objective_gain_over_baseline=None,
            superior_or_equal=False,
            violations=solve_violations or ("solve_result_not_feasible",),
            approval_verified=True,
            approval_receipt_hash=approval_receipt_hash,
        )

    is_multiperiod = _is_multiperiod_domain(options_by_entity)
    if is_multiperiod:
        slot_count = _decision_slot_count(options_by_entity)
        baseline_options = []
        missing_matches = []
        extra_keys: list[str] = []
        seen_entities: set[str] = set()
        for raw_key, target_action in sorted(baseline.actions_by_entity.items()):
            if "@" in raw_key:
                entity_id, period_key = raw_key.rsplit("@", 1)
            else:
                entity_id, period_key = raw_key, ""
            if entity_id not in options_by_entity:
                extra_keys.append(raw_key)
                continue
            seen_entities.add(entity_id)
            matched = next(
                (
                    opt
                    for opt in options_by_entity[entity_id]
                    if opt.action is target_action
                    and _normalized_period_key(opt.period_key) == _normalized_period_key(period_key)
                ),
                None,
            )
            if matched is None:
                missing_matches.append(raw_key)
            else:
                baseline_options.append(matched)
        if seen_entities != set(options_by_entity) or extra_keys:
            violations_domain: list[str] = []
            if not seen_entities.issuperset(options_by_entity):
                violations_domain.append("incomplete_action_domain")
            if extra_keys:
                violations_domain.append("extra_baseline_entities")
            return receipt(
                baseline_feasible=False,
                baseline_objective_value=None,
                solver_objective_value=recomputed_solve.objective_value,
                objective_gain_over_baseline=None,
                superior_or_equal=False,
                violations=tuple(violations_domain or ["domain_mismatch"]),
                approval_verified=True,
                approval_receipt_hash=approval_receipt_hash,
            )
        if missing_matches or _has_state_continuity_violation(baseline_options, options_by_entity):
            return receipt(
                baseline_feasible=False,
                baseline_objective_value=None,
                solver_objective_value=recomputed_solve.objective_value,
                objective_gain_over_baseline=None,
                superior_or_equal=False,
                violations=("missing_action_option_for_entity",),
                approval_verified=True,
                approval_receipt_hash=approval_receipt_hash,
            )
        baseline_candidate = _candidate_from_selected(
            baseline_options, constraints, risk_penalty, decision_slot_count=slot_count
        )
        is_feasible = _is_feasible(baseline_candidate, constraints, options_by_entity=options_by_entity)
    else:
        baseline_entities = set(baseline.actions_by_entity.keys())
        problem_entities = set(options_by_entity.keys())

        if baseline_entities != problem_entities:
            violations: list[str] = []
            if not baseline_entities.issuperset(problem_entities):
                violations.append("incomplete_action_domain")
            if not baseline_entities.issubset(problem_entities):
                violations.append("extra_baseline_entities")
            if not violations:
                violations.append("domain_mismatch")

            return receipt(
                baseline_feasible=False,
                baseline_objective_value=None,
                solver_objective_value=recomputed_solve.objective_value,
                objective_gain_over_baseline=None,
                superior_or_equal=False,
                violations=tuple(violations),
                approval_verified=True,
                approval_receipt_hash=approval_receipt_hash,
            )

        baseline_options = []
        missing_matches = []
        for entity_id in sorted(options_by_entity):
            target_action = baseline.actions_by_entity[entity_id]
            matched = next((opt for opt in options_by_entity[entity_id] if opt.action is target_action), None)
            if matched is None:
                missing_matches.append(entity_id)
            else:
                baseline_options.append(matched)

        if missing_matches or len(baseline_options) != len(options_by_entity):
            return receipt(
                baseline_feasible=False,
                baseline_objective_value=None,
                solver_objective_value=recomputed_solve.objective_value,
                objective_gain_over_baseline=None,
                superior_or_equal=False,
                violations=("missing_action_option_for_entity",),
                approval_verified=True,
                approval_receipt_hash=approval_receipt_hash,
            )

        baseline_candidate = _candidate_from_selected(baseline_options, constraints, risk_penalty)
        is_feasible = _is_feasible(baseline_candidate, constraints)

    if not is_feasible:
        violations: list[str] = []
        if _decimal_exceeds_cap(
            [_effective_budget_cost(opt, constraints) for opt in baseline_options],
            constraints.max_budget,
        ):
            violations.append("max_budget")
        for period_key, period_cap in constraints.max_budget_by_period.items():
            if _decimal_exceeds_cap(
                [
                    _effective_budget_cost(opt, constraints)
                    for opt in baseline_options
                    if _normalized_period_key(opt.period_key) == period_key
                ],
                period_cap,
            ):
                violations.append(f"max_budget_by_period.{period_key}")
        if (
            constraints.min_expected_gross_margin is not None
            and _decimal_below_floor(
                [opt.expected_gross_margin for opt in baseline_options],
                constraints.min_expected_gross_margin,
            )
        ):
            violations.append("min_expected_gross_margin")
        if (
            constraints.min_capacity_delta is not None
            and baseline_candidate.capacity_delta < constraints.min_capacity_delta
        ):
            violations.append("min_capacity_delta")
        if (
            constraints.max_average_risk is not None
            and baseline_candidate.average_risk > constraints.max_average_risk
        ):
            violations.append("max_average_risk")
        for action, minimum in constraints.min_action_counts.items():
            if baseline_candidate.action_counts.get(action, 0) < minimum:
                violations.append(f"min_action_counts.{action.value}")
        for action, maximum in constraints.max_action_counts.items():
            if baseline_candidate.action_counts.get(action, 0) > maximum:
                violations.append(f"max_action_counts.{action.value}")
        if constraints.lease_constraint_active and any(
            not _option_is_lease_admissible(opt, constraints) for opt in baseline_options
        ):
            violations.append("lease_admissibility")
        if _has_destination_site_conflict(baseline_options):
            violations.append("destination_site_exclusivity")

        return receipt(
            baseline_feasible=False,
            baseline_objective_value=baseline_candidate.objective_value,
            solver_objective_value=recomputed_solve.objective_value,
            objective_gain_over_baseline=None,
            superior_or_equal=False,
            violations=tuple(violations),
            approval_verified=True,
            approval_receipt_hash=approval_receipt_hash,
        )

    gain = recomputed_solve.objective_value - baseline_candidate.objective_value
    superior_or_equal = solve_result.solver_status == STATUS_OPTIMAL and (
        recomputed_solve.objective_value >= baseline_candidate.objective_value
    )
    return receipt(
        baseline_feasible=True,
        baseline_objective_value=baseline_candidate.objective_value,
        solver_objective_value=recomputed_solve.objective_value,
        objective_gain_over_baseline=gain,
        superior_or_equal=superior_or_equal,
        violations=() if superior_or_equal else ("solver_not_superior_to_baseline",),
        approval_verified=True,
        approval_receipt_hash=approval_receipt_hash,
    )


def _entity_trajectory_dp_bound(
    eval_options: Sequence[ActionOption],
    full_options: Sequence[ActionOption],
    *,
    metric: Callable[[ActionOption], float],
    take_max: bool,
) -> Decimal | None:
    """Compute exact min or max metric over valid state-continuous trajectories for one entity."""
    by_period_all: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for opt in full_options:
        by_period_all[_normalized_period_key(opt.period_key)].append(opt)
    ordered_periods = sorted(by_period_all, key=_period_sort_key)
    if not ordered_periods:
        return None
    by_period_eval: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for opt in eval_options:
        by_period_eval[_normalized_period_key(opt.period_key)].append(opt)

    is_candidate = _is_candidate_entity_options(full_options)
    # States: "unopened", "opened", "exited"
    # Existing stores start in "opened" (active); candidates start in "unopened".
    states: dict[str, Decimal] = (
        {"unopened": Decimal("0")} if is_candidate else {"opened": Decimal("0")}
    )
    better = max if take_max else min

    for period in ordered_periods:
        next_states: dict[str, Decimal] = {}
        if "exited" in states:
            next_states["exited"] = states["exited"]
        for opt in by_period_eval.get(period, ()):
            val = _decimal_value(metric(opt))
            if opt.action is NetworkAction.OPEN:
                if "unopened" in states:
                    cand = states["unopened"] + val
                    next_states["opened"] = (
                        better(next_states["opened"], cand) if "opened" in next_states else cand
                    )
            elif opt.action is NetworkAction.EXIT:
                if "opened" in states:
                    cand = states["opened"] + val
                    next_states["exited"] = (
                        better(next_states["exited"], cand) if "exited" in next_states else cand
                    )
            elif opt.action in {NetworkAction.IMPROVE, NetworkAction.MOVE}:
                if "opened" in states:
                    cand = states["opened"] + val
                    next_states["opened"] = (
                        better(next_states["opened"], cand) if "opened" in next_states else cand
                    )
            else:  # KEEP
                for state_name in ("unopened", "opened"):
                    if state_name in states:
                        cand = states[state_name] + val
                        next_states[state_name] = (
                            better(next_states[state_name], cand)
                            if state_name in next_states
                            else cand
                        )
        states = next_states
        if not states:
            return None
    return better(states.values())


def _entity_has_valid_trajectory(
    eval_options: Sequence[ActionOption],
    *,
    full_options: Sequence[ActionOption],
) -> bool:
    return (
        _entity_trajectory_dp_bound(
            eval_options,
            full_options,
            metric=lambda _opt: 0.0,
            take_max=False,
        )
        is not None
    )


def _sum_trajectory_bound(
    eval_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    full_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    *,
    metric: Callable[[ActionOption], float],
    take_max: bool,
) -> Decimal:
    total = Decimal("0")
    for entity_id, eval_opts in eval_options_by_entity.items():
        if not eval_opts:
            continue
        bound = _entity_trajectory_dp_bound(
            eval_opts,
            full_options_by_entity[entity_id],
            metric=metric,
            take_max=take_max,
        )
        if bound is not None:
            total += bound
    return total


def _sum_period_min_floor(
    eval_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    full_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    *,
    period_key: str,
    metric: Callable[[ActionOption], float],
) -> Decimal:
    """Minimum sum across entities in `period_key` (0.0 if entity may exit earlier)."""
    return _sum_trajectory_bound(
        eval_options_by_entity,
        full_options_by_entity,
        metric=lambda opt: (
            float(metric(opt)) if _normalized_period_key(opt.period_key) == period_key else 0.0
        ),
        take_max=False,
    )


def _min_sum_metric(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]], metric: Any
) -> Decimal:
    grouped: defaultdict[str, list[Decimal]] = defaultdict(list)
    for entity, options in options_by_entity.items():
        grouped[entity].extend(_decimal_value(metric(option)) for option in options)
    return sum((min(values) for values in grouped.values() if values), Decimal("0"))


def _max_metric(options_by_entity: dict[str, tuple[ActionOption, ...]], metric: Any) -> Decimal:
    grouped: defaultdict[str, list[Decimal]] = defaultdict(list)
    for entity, options in options_by_entity.items():
        grouped[entity].extend(_decimal_value(metric(option)) for option in options)
    return sum((max(values) for values in grouped.values() if values), Decimal("0"))


def _min_metric(options_by_entity: dict[str, tuple[ActionOption, ...]], metric: Any) -> float:
    grouped: defaultdict[str, list[float]] = defaultdict(list)
    for entity, options in options_by_entity.items():
        grouped[entity].extend(float(metric(option)) for option in options)
    return sum(min(values) for values in grouped.values() if values) / len(grouped) if grouped else 0.0


def _min_budget_floors_with_required_action_counts(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    *,
    full_options_by_entity: dict[str, tuple[ActionOption, ...]] | None = None,
) -> tuple[Decimal | None, Decimal | None, bool]:
    if not constraints.min_action_counts:
        return None, None, False
    if any(not options for options in options_by_entity.values()):
        return None, None, False
    full_map = full_options_by_entity if full_options_by_entity is not None else options_by_entity
    is_multiperiod = _is_multiperiod_domain(full_map)
    for action, minimum in constraints.min_action_counts.items():
        available = (
            int(
                _sum_trajectory_bound(
                    options_by_entity,
                    full_map,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=True,
                )
            )
            if is_multiperiod
            else sum(
                1
                for options in options_by_entity.values()
                if any(o.action is action for o in options)
            )
        )
        if available < minimum:
            return None, None, False

    entities = sorted(options_by_entity)
    trajectories_by_entity: list[list[tuple[ActionOption, ...]]] = []
    combinations = 1
    for entity in entities:
        trajs = _entity_trajectories(
            options_by_entity[entity],
            full_options=full_map[entity],
            max_trajectories=MAX_INDEPENDENT_DECISION_COMBINATIONS,
        )
        if not trajs:
            return None, None, False
        combinations *= len(trajs)
        if combinations > MAX_INDEPENDENT_DECISION_COMBINATIONS:
            raise _IndependentSearchLimit(
                "independent NetPlan search exceeds "
                f"{MAX_INDEPENDENT_DECISION_COMBINATIONS} decision combinations; "
                "reduce scenario size for exhaustive verification"
            )
        trajectories_by_entity.append(trajs)

    best_effective: Decimal | None = None
    best_base: Decimal | None = None
    found_ignoring_conflicts = False
    for chosen_trajs in product(*trajectories_by_entity):
        selected = tuple(option for traj in chosen_trajs for option in traj)
        counts = Counter(option.action for option in selected)
        if not all(
            counts.get(action, 0) >= minimum
            for action, minimum in constraints.min_action_counts.items()
        ):
            continue
        found_ignoring_conflicts = True
        if _has_destination_site_conflict(selected):
            continue
        effective = _decimal_sum([_effective_budget_cost(option, constraints) for option in selected])
        base = _decimal_sum([_base_budget_cost(option, constraints) for option in selected])
        best_effective = effective if best_effective is None else min(best_effective, effective)
        best_base = base if best_base is None else min(best_base, base)
    return best_effective, best_base, (found_ignoring_conflicts and best_effective is None)


def _near(left: float, right: float, *, tolerance: float = 1e-6) -> bool:
    return abs(left - right) <= tolerance


def solve_network_plan(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float = 100_000.0,
    alternative_limit: int = DEFAULT_ALTERNATIVE_LIMIT,
    isolate_process: bool = True,
) -> NetworkPlanSolveResult:
    """Public solver entrypoint with process isolation contract."""
    if isolate_process:
        return run_in_process_isolation(
            _solve_network_plan_impl,
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
            alternative_limit=alternative_limit,
        )
    return _solve_network_plan_impl(
        options_by_entity=options_by_entity,
        constraints=constraints,
        risk_penalty=risk_penalty,
        alternative_limit=alternative_limit,
    )


__all__ = [
    "DEFAULT_ALTERNATIVE_LIMIT",
    "SOLVER_VERSION",
    "STATUS_FEASIBLE",
    "STATUS_INFEASIBLE",
    "STATUS_OPTIMAL",
    "NetworkPlanCandidate",
    "NetworkPlanSolveResult",
    "build_feasible_candidates",
    "compare_solver_against_management_baseline",
    "compute_solver_problem_hash",
    "diagnose_infeasible",
    "solve_network_plan",
]
