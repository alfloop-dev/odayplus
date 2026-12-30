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
from dataclasses import dataclass, field, replace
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
    RESERVED_PERIOD_KEY_DELIMITER,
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
    OptionDomainContractError,
    _validate_period_key_delimiter,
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
    # Legacy durable single-period candidates predate this field. Their bare
    # entity keys remain valid; old multi-period candidates fail the independent
    # context comparison below and must be re-solved, never inferred from a
    # possibly truncated selection.
    is_multiperiod: bool = False

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Reload an alternative persisted before it declared constraint classes.

        Both sets reload empty, exactly as ``NetworkPlanSolveResult`` already
        reloads: nothing was declared. They are never inferred from the current
        constraints, so the approval gate still refuses such an alternative as
        an undisclosed solve until the scenario is solved again.
        """
        restored = dict(state)
        restored.setdefault("modelled_constraint_classes", ())
        restored.setdefault("unmodelled_constraint_classes", ())
        self.__dict__.update(restored)

    @property
    def action_signature(self) -> tuple[tuple[str, str], ...]:
        return _action_signature_for_actions(self.actions, is_multiperiod=self.is_multiperiod)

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
    if result.action is not option.action:
        return False
    if (
        constraints.max_lease_overlap_days is not None
        and result.overlap_window_days is not None
        and result.overlap_window_days > constraints.max_lease_overlap_days
    ):
        return False
    if option.action is NetworkAction.OPEN:
        expected_dest = _occupied_destination_site_id(option)
        if not expected_dest or result.entity_id.strip() != expected_dest:
            return False
    elif option.action is NetworkAction.MOVE:
        if not _occupied_destination_site_id(option) or _lease_source_site_id(option) is None:
            return False
    elif not _is_candidate_defer_option(option):
        if not result.entity_id.strip() or " -> " in result.entity_id:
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
        return float(option.lease_admissibility.adjusted_budget_cost)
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
        return max(0.0, float(result.lease_cost_delta))
    effective_dec = _decimal_value(float(result.adjusted_budget_cost))
    base_dec = _decimal_value(float(option.budget_cost))
    if result.status is LeaseAdmissibilityStatus.PENALTY_REQUIRED:
        if effective_dec > base_dec:
            return float(effective_dec - base_dec)
        return float(effective_dec)
    return max(0.0, float(effective_dec - base_dec))


def _base_budget_cost(
    option: ActionOption,
    constraints: NetPlanConstraints,
) -> float:
    """Return the non-lease base budget cost for an option."""
    effective = _effective_budget_cost(option, constraints)
    surcharge = _lease_cost_surcharge(option, constraints)
    return max(0.0, float(_decimal_value(effective) - _decimal_value(surcharge)))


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


def _global_ordered_periods(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> tuple[str, ...]:
    return _ordered_periods(options_by_entity) or ("",)


def _entity_reachable_sites(
    entity_id: str,
    options: Sequence[ActionOption],
) -> tuple[str, ...]:
    entity_is_candidate = _is_candidate_entity_options(options)
    return tuple(
        sorted(
            (set() if entity_is_candidate else {entity_id.strip()})
            | {
                site
                for opt in options
                if opt.action in {NetworkAction.OPEN, NetworkAction.MOVE}
                for site in (_occupied_destination_site_id(opt),)
                if site
            }
        )
    )


def _physical_site_occupancy_conflicts(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Return ``(period_key, site_id) -> colliding entity_ids`` for physical double-occupancy."""
    if not selected:
        return {}
    global_periods = (
        _global_ordered_periods(options_by_entity)
        if options_by_entity is not None
        else _global_ordered_periods({"_": selected})
    )
    period_to_idx = {pk: idx for idx, pk in enumerate(global_periods)}
    by_entity_period: defaultdict[str, dict[str, ActionOption]] = defaultdict(dict)
    for option in selected:
        by_entity_period[option.entity_id][_normalized_period_key(option.period_key)] = option

    occupants: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for entity_id in sorted(by_entity_period):
        entity_opts = (
            options_by_entity.get(entity_id, ())
            if options_by_entity is not None
            else ()
        )
        is_candidate = (
            _is_candidate_entity_options(entity_opts)
            if entity_opts
            else _is_candidate_entity_options(list(by_entity_period[entity_id].values()))
        )
        if entity_opts:
            first_p_idx = min(
                period_to_idx[_normalized_period_key(opt.period_key)]
                for opt in entity_opts
            )
        else:
            first_p_idx = min(period_to_idx[pk] for pk in by_entity_period[entity_id])
        active_site: str | None = None if is_candidate else entity_id.strip()
        for p_idx, pk in enumerate(global_periods):
            if p_idx < first_p_idx:
                continue
            action = by_entity_period[entity_id].get(pk)
            occupied_now: set[str] = set()
            if active_site is not None:
                occupied_now.add(active_site)
            if action is not None:
                if action.action in {NetworkAction.OPEN, NetworkAction.MOVE}:
                    dest = _occupied_destination_site_id(action)
                    if dest:
                        occupied_now.add(dest)
                    active_site = dest
                elif action.action is NetworkAction.EXIT:
                    active_site = None
            for site in occupied_now:
                occupants[(pk, site)].add(entity_id)
    return {
        key: tuple(sorted(entities))
        for key, entities in sorted(occupants.items())
        if len(entities) > 1
    }


def _has_physical_site_occupancy_conflict(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
) -> bool:
    return bool(_physical_site_occupancy_conflicts(selected, options_by_entity))


def _terminated_store_lease_reuse_conflicts(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
    *,
    constraints: NetPlanConstraints | None = None,
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Return ``(period_key, site_id) -> entities`` when a store lease is reused after EXIT/MOVE."""
    if not selected or constraints is None or not constraints.lease_constraint_active:
        return {}
    global_periods = (
        _global_ordered_periods(options_by_entity)
        if options_by_entity is not None
        else _global_ordered_periods({"_": selected})
    )
    by_period: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for option in selected:
        if (
            option.action
            in {
                NetworkAction.KEEP,
                NetworkAction.IMPROVE,
                NetworkAction.MOVE,
                NetworkAction.EXIT,
            }
            and not _is_candidate_defer_option(option)
        ):
            by_period[_normalized_period_key(option.period_key)].append(option)

    terminated_by: defaultdict[str, set[str]] = defaultdict(set)
    conflicts: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for pk in global_periods:
        period_options = by_period.get(pk, ())
        for option in period_options:
            src = _lease_source_site_id(option)
            if src is not None and src in terminated_by:
                conflicts[(pk, src)].update(terminated_by[src])
                conflicts[(pk, src)].add(option.entity_id)
        for option in period_options:
            if option.action in {NetworkAction.EXIT, NetworkAction.MOVE}:
                src = _lease_source_site_id(option)
                if src is not None:
                    terminated_by[src].add(option.entity_id)
    return {
        key: tuple(sorted(entities))
        for key, entities in sorted(conflicts.items())
    }


def _has_terminated_store_lease_reuse(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
    *,
    constraints: NetPlanConstraints | None = None,
) -> bool:
    return bool(
        _terminated_store_lease_reuse_conflicts(
            selected,
            options_by_entity,
            constraints=constraints,
        )
    )


def _scaled_integer_values_decimal(values: Sequence[Decimal]) -> tuple[int, ...]:
    """Losslessly scale declared Decimal values, never round a hard constraint."""
    if not values:
        return ()
    ratios = [value.as_integer_ratio() for value in values]
    denominator = lcm(*(den for _num, den in ratios))
    integers = [num * (denominator // den) for num, den in ratios]
    divisor = gcd(*integers) or 1
    integers = [value // divisor for value in integers]
    if sum(abs(value) for value in integers) >= (1 << 62):
        raise ValueError("hard constraint precision/range exceeds CP-SAT int64 capacity")
    return tuple(integers)


def _scaled_integer_values(values: Sequence[float]) -> tuple[int, ...]:
    """Losslessly scale declared decimal values, never round a hard constraint.

    CP-SAT uses these same coefficients that independent resource checks use.
    Reject unrepresentable int64 expressions rather than relaxing a constraint.
    """
    return _scaled_integer_values_decimal([_decimal_value(value) for value in values])


def _decimal_value(value: float) -> Decimal:
    return Decimal(str(value))


def _decimal_sum(values: Sequence[float]) -> Decimal:
    return sum((_decimal_value(value) for value in values), Decimal("0"))


def _exact_objective_decimal(
    selected: Sequence[ActionOption],
    risk_penalty: float,
) -> Decimal:
    expected_gm_dec = _decimal_sum([option.expected_gross_margin for option in selected])
    divisor = len(selected)
    if not divisor:
        return expected_gm_dec
    risk_sum_dec = _decimal_sum([option.risk_score for option in selected])
    return expected_gm_dec - (_decimal_value(risk_penalty) * risk_sum_dec / Decimal(divisor))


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


def _canonical_options_by_entity(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> dict[str, tuple[ActionOption, ...]]:
    """Return entity options in the canonical sorted-entity order used by problem_hash."""
    return {
        entity_id: tuple(options_by_entity[entity_id])
        for entity_id in sorted(options_by_entity)
    }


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


def _is_candidate_defer_option(option: ActionOption) -> bool:
    base_cost = (
        option.lease_admissibility.base_budget_cost
        if option.lease_admissibility is not None
        and option.lease_admissibility.base_budget_cost is not None
        else option.budget_cost
    )
    return (
        option.action is NetworkAction.KEEP
        and "defer_candidate_site" in option.notes
        and float(base_cost) == 0.0
        and float(option.expected_gross_margin) == 0.0
    )


def _is_candidate_entity_options(options: Sequence[ActionOption]) -> bool:
    return any(
        option.action is NetworkAction.OPEN or "defer_candidate_site" in option.notes
        for option in options
    )


def _requires_prior_open_for_candidate(
    option: ActionOption,
    *,
    is_multiperiod: bool,
) -> bool:
    if option.action in {NetworkAction.IMPROVE, NetworkAction.MOVE, NetworkAction.EXIT}:
        return True
    return (
        is_multiperiod
        and option.action is NetworkAction.KEEP
        and not _is_candidate_defer_option(option)
    )


_UNASSIGNED_MOVE_DESTINATIONS = ("unassigned-destination", "missing-dest")


def _extract_move_lease_source(entity_id: str, expected_dest: str) -> str | None:
    """Return the full MOVE source site ID when ``entity_id`` ends with `` -> <expected_dest>``."""
    trimmed = entity_id.strip()
    if not expected_dest or not trimmed.endswith(expected_dest):
        return None
    prefix, sep, trailing = trimmed[: len(trimmed) - len(expected_dest)].rpartition(" -> ")
    if not sep or trailing.strip():
        return None
    source = prefix.strip()
    return source or None


def _lease_source_site_id(option: ActionOption) -> str | None:
    if (
        option.lease_admissibility is None
        or option.action is NetworkAction.OPEN
        or _is_candidate_defer_option(option)
    ):
        return None
    if option.action is NetworkAction.MOVE:
        entity_id = option.lease_admissibility.entity_id
        expected_dest = _occupied_destination_site_id(option)
        if expected_dest is not None:
            return _extract_move_lease_source(entity_id, expected_dest)
        for placeholder in _UNASSIGNED_MOVE_DESTINATIONS:
            source = _extract_move_lease_source(entity_id, placeholder)
            if source is not None:
                return source
        return None
    source = option.lease_admissibility.entity_id.strip()
    return source or None


def _action_slot_key_pairs(
    actions: Sequence[ActionOption],
    *,
    is_multiperiod: bool,
) -> tuple[tuple[str, NetworkAction], ...]:
    """Build slot keys using the FULL problem's period domain, never the selected subset.

    An early EXIT still belongs to a multi-period problem even though no later
    actions are selected. Single-period problems retain the bare entity contract.
    """
    use_period_key = is_multiperiod
    pairs: list[tuple[str, NetworkAction]] = []
    seen_keys: set[str] = set()
    for action in actions:
        if use_period_key:
            period = _validate_period_key_delimiter(_normalized_period_key(action.period_key))
            key = f"{action.entity_id}{RESERVED_PERIOD_KEY_DELIMITER}{period}"
        else:
            key = action.entity_id
        if key in seen_keys:
            raise ValueError(f"action slot key collision: {key!r}")
        seen_keys.add(key)
        pairs.append((key, action.action))
    return tuple(pairs)


def _action_signature_for_actions(
    actions: Sequence[ActionOption],
    *,
    is_multiperiod: bool,
) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((key, action.value) for key, action in _action_slot_key_pairs(
            actions, is_multiperiod=is_multiperiod
        ))
    )


def _require_sequencing_inputs(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
    constraints: NetPlanConstraints,
) -> None:
    if not (constraints.sequencing_constraint_active or constraints.has_period_caps):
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
    if constraints.sequencing_constraint_active and len(periods) < 2:
        raise ValueError(
            "multi-period per-period constraints require at least two distinct period_key values"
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


def _require_declared_constraint_inputs(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
    constraints: NetPlanConstraints,
) -> None:
    """Run every declared constraint input check before any feasibility early-return."""
    _require_sequencing_inputs(options_by_entity, constraints)
    if constraints.lease_constraint_active:
        _require_lease_admissibility(options_by_entity)
    for attribute, cap, label in (
        ("construction_days", constraints.max_construction_days, "max_construction_days"),
        ("equipment_units", constraints.max_equipment_units, "max_equipment_units"),
        ("labour_headcount", constraints.max_labour_headcount, "max_labour_headcount"),
    ):
        if cap is not None:
            _require_declared_resource(options_by_entity, attribute, label)
    if constraints.min_coverage_delta is not None:
        _require_declared_resource(options_by_entity, "coverage_delta", "min_coverage_delta")
    if constraints.max_open_per_dilution_zone is not None:
        _require_open_options_declare_zone(options_by_entity)


def _has_state_continuity_violation(
    selected: Sequence[ActionOption],
    options_by_entity: Mapping[str, Sequence[ActionOption]] | None = None,
    *,
    constraints: NetPlanConstraints | None = None,
) -> bool:
    by_entity: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for option in selected:
        by_entity[option.entity_id].append(option)

    if options_by_entity is not None and set(by_entity) != set(options_by_entity):
        return True

    expected_groups = (
        _entity_period_groups(options_by_entity) if options_by_entity is not None else None
    )
    domain_is_multiperiod = (
        _is_multiperiod_domain(options_by_entity)
        if options_by_entity is not None
        else len(
            {
                _normalized_period_key(option.period_key)
                for option in selected
                if _normalized_period_key(option.period_key)
            }
        )
        > 1
    )
    lease_active = bool(constraints is not None and constraints.lease_constraint_active)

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
        entity_multiperiod = domain_is_multiperiod or (
            expected_groups is not None and len(expected_groups[entity_id]) > 1
        )
        opened = False
        active_site: str | None = None if is_candidate else entity_id
        exited_index: int | None = None
        for idx, action in enumerate(ordered):
            if is_candidate and _requires_prior_open_for_candidate(
                action, is_multiperiod=entity_multiperiod
            ):
                if not opened:
                    return True
            if action.action is NetworkAction.EXIT:
                if lease_active and (
                    active_site is None or _lease_source_site_id(action) != active_site
                ):
                    return True
                exited_index = idx
                if idx < len(ordered) - 1:
                    return True
                break
            if action.action is NetworkAction.OPEN:
                opened = True
                dest_site = _occupied_destination_site_id(action)
                if lease_active and dest_site is None:
                    return True
                active_site = dest_site
            elif is_candidate and _is_candidate_defer_option(action):
                if opened:
                    return True
                continue
            elif action.action is NetworkAction.MOVE:
                dest_site = _occupied_destination_site_id(action)
                if lease_active and (
                    active_site is None
                    or _lease_source_site_id(action) != active_site
                    or dest_site is None
                ):
                    return True
                if dest_site is not None:
                    active_site = dest_site
            else:
                if lease_active and (
                    active_site is None or _lease_source_site_id(action) != active_site
                ):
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
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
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
    entity_multiperiod = (
        is_multiperiod if is_multiperiod is not None else len(ordered_periods) > 1
    )
    lease_active = bool(constraints is not None and constraints.lease_constraint_active)
    entity_id = ref_options[0].entity_id if ref_options else ""
    initial_state: tuple[bool, str | None] = (
        (False, None) if is_candidate else (True, entity_id if lease_active else None)
    )

    # Backward reachability pruning: avoid exponential prefix exploration when a
    # later period has no valid completion (e.g. budget-filtered final period).
    possible_states: set[tuple[bool, str | None]] = {initial_state}
    if lease_active:
        candidate_sites = (
            (set() if is_candidate else {entity_id})
            | {
                site
                for opt in ref_options
                if opt.action in {NetworkAction.OPEN, NetworkAction.MOVE}
                for site in (_occupied_destination_site_id(opt),)
                if site
            }
        )
        for site in candidate_sites:
            possible_states.add((True, site))
    else:
        possible_states.add((True, None))

    def _transition(
        state: tuple[bool, str | None], opt: ActionOption
    ) -> tuple[bool, bool, tuple[bool, str | None] | None]:
        opened, active_site = state
        if is_candidate and _requires_prior_open_for_candidate(
            opt, is_multiperiod=entity_multiperiod
        ):
            if not opened:
                return False, False, None
        if opt.action is NetworkAction.OPEN:
            if opened:
                return False, False, None
            dest_site = _occupied_destination_site_id(opt) if lease_active else None
            if lease_active and dest_site is None:
                return False, False, None
            return True, False, (True, dest_site)
        if opt.action is NetworkAction.EXIT:
            if lease_active and (
                active_site is None or _lease_source_site_id(opt) != active_site
            ):
                return False, False, None
            return True, True, None
        if is_candidate and _is_candidate_defer_option(opt):
            if opened:
                return False, False, None
            return True, False, (opened, active_site)
        if opt.action is NetworkAction.MOVE:
            if lease_active:
                dest_site = _occupied_destination_site_id(opt)
                if (
                    active_site is None
                    or _lease_source_site_id(opt) != active_site
                    or dest_site is None
                ):
                    return False, False, None
                return True, False, (opened, dest_site)
            return True, False, (opened, active_site)
        # Non-defer KEEP or IMPROVE
        if lease_active and (
            active_site is None or _lease_source_site_id(opt) != active_site
        ):
            return False, False, None
        return True, False, (opened, active_site)

    can_complete: list[set[tuple[bool, str | None]]] = [
        set() for _ in range(len(period_lists) + 1)
    ]
    can_complete[len(period_lists)] = set(possible_states)
    for idx in range(len(period_lists) - 1, -1, -1):
        reachable = can_complete[idx + 1]
        for state in possible_states:
            for opt in period_lists[idx]:
                valid, is_terminal, next_state = _transition(state, opt)
                if not valid:
                    continue
                if is_terminal or (next_state is not None and next_state in reachable):
                    can_complete[idx].add(state)
                    break

    if initial_state not in can_complete[0]:
        return []

    trajectories: list[tuple[ActionOption, ...]] = []
    visited_steps = 0
    step_limit = (
        max(max_trajectories * 4, 400_000) if max_trajectories is not None else None
    )

    def _append_trajectory(traj: tuple[ActionOption, ...]) -> None:
        trajectories.append(traj)
        if max_trajectories is not None and len(trajectories) > max_trajectories:
            raise _IndependentSearchLimit(
                "independent NetPlan search exceeds "
                f"{max_trajectories} decision combinations; "
                "reduce scenario size for exhaustive verification"
            )

    def _walk(idx: int, state: tuple[bool, str | None], acc: list[ActionOption]) -> None:
        nonlocal visited_steps
        if idx >= len(period_lists):
            _append_trajectory(tuple(acc))
            return
        for opt in period_lists[idx]:
            visited_steps += 1
            if step_limit is not None and visited_steps > step_limit:
                raise _IndependentSearchLimit(
                    "independent NetPlan search exceeds "
                    f"{max_trajectories} decision combinations; "
                    "reduce scenario size for exhaustive verification"
                )
            valid, is_terminal, next_state = _transition(state, opt)
            if not valid:
                continue
            acc.append(opt)
            if is_terminal:
                _append_trajectory(tuple(acc))
            elif next_state is not None and next_state in can_complete[idx + 1]:
                _walk(idx + 1, next_state, acc)
            acc.pop()

    _walk(0, initial_state, [])
    return trajectories


def _candidate_from_selected(
    selected: Sequence[ActionOption],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    *,
    options_by_entity: Mapping[str, Sequence[ActionOption]],
) -> NetworkPlanCandidate:
    expected_gm = float(_decimal_sum([option.expected_gross_margin for option in selected]))
    budget = float(_decimal_sum([_effective_budget_cost(option, constraints) for option in selected]))
    divisor = len(selected)
    risk_sum_dec = _decimal_sum([option.risk_score for option in selected])
    average_risk = float(risk_sum_dec / Decimal(divisor)) if divisor else 0.0
    capacity = sum(option.capacity_delta for option in selected)
    counts = Counter(option.action for option in selected)
    objective = float(_exact_objective_decimal(selected, risk_penalty))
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
        is_multiperiod=_is_multiperiod_domain(options_by_entity),
    )


def _candidate_rank_key(
    item: NetworkPlanCandidate,
    *,
    risk_penalty: float | None = None,
) -> tuple[Any, ...]:
    if risk_penalty is not None:
        return (
            -_exact_objective_decimal(item.actions, risk_penalty),
            -item.objective_value,
            -_decimal_sum([action.expected_gross_margin for action in item.actions]),
            _decimal_sum([action.budget_cost for action in item.actions]),
            item.average_risk,
            item.action_signature,
        )
    return (
        -item.objective_value,
        -item.expected_gross_margin,
        item.budget_usage,
        item.average_risk,
        item.action_signature,
    )


def _selected_action_count_bounds(
    options_by_entity: Mapping[str, Sequence[ActionOption]],
    constraints: NetPlanConstraints,
) -> tuple[int, int] | None:
    """Return exact (min_selected, max_selected) action count over valid trajectories."""
    if not options_by_entity:
        return None
    is_multiperiod = _is_multiperiod_domain(options_by_entity)
    min_total = 0
    max_total = 0
    for options in options_by_entity.values():
        eval_options = (
            tuple(opt for opt in options if _option_is_lease_admissible(opt, constraints))
            if constraints.lease_constraint_active
            else tuple(options)
        )
        if not eval_options:
            return None
        entity_min = _entity_trajectory_dp_bound(
            eval_options,
            options,
            metric=lambda _opt: Decimal("1"),
            take_max=False,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        )
        entity_max = _entity_trajectory_dp_bound(
            eval_options,
            options,
            metric=lambda _opt: Decimal("1"),
            take_max=True,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        )
        if entity_min is None or entity_max is None:
            return None
        min_total += int(entity_min)
        max_total += int(entity_max)
    return min_total, max_total


def _solve_scip_reference_mip(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    exact_int_limit: int | None = None,
) -> tuple[str, tuple[ActionOption, ...] | None]:
    """Solve the NetPlan MILP with SCIP using exact scaled integer hard constraints."""
    _require_declared_constraint_inputs(options_by_entity, constraints)
    bounds = _selected_action_count_bounds(options_by_entity, constraints)
    if bounds is None:
        solver_probe = _pywraplp().Solver.CreateSolver("SCIP")
        if not solver_probe:
            return "unavailable", None
        return "infeasible", None
    min_k, max_k = bounds
    constrain_count = min_k < max_k
    best_candidate: NetworkPlanCandidate | None = None
    best_selected: tuple[ActionOption, ...] | None = None
    saw_feasible_only = False
    for target_count in range(min_k, max_k + 1):
        status, selected = _solve_scip_for_action_count(
            options_by_entity=options_by_entity,
            constraints=constraints,
            risk_penalty=risk_penalty,
            exact_int_limit=exact_int_limit,
            fixed_action_count=target_count,
            constrain_count=constrain_count,
        )
        if status in {"unavailable", "unproven"}:
            return status, None
        if status == "infeasible":
            continue
        if status == "feasible":
            saw_feasible_only = True
        assert selected is not None
        candidate = _candidate_from_selected(
            selected, constraints, risk_penalty, options_by_entity=options_by_entity
        )
        if best_candidate is None or _candidate_rank_key(
            candidate, risk_penalty=risk_penalty
        ) < _candidate_rank_key(best_candidate, risk_penalty=risk_penalty):
            best_candidate = candidate
            best_selected = selected
    if best_selected is None:
        return "infeasible", None
    return ("feasible" if saw_feasible_only else "optimal"), best_selected


def _solve_scip_for_action_count(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    risk_penalty: float,
    exact_int_limit: int | None = None,
    fixed_action_count: int,
    constrain_count: bool,
) -> tuple[str, tuple[ActionOption, ...] | None]:
    """Solve one SCIP MILP slice for a fixed selected action count."""
    solver = _pywraplp().Solver.CreateSolver("SCIP")
    if not solver:
        return "unavailable", None

    solver.SetTimeLimit(10_000)
    solver.SetSolverSpecificParametersAsString("limits/gap = 0.0\n")

    canonical_options = _canonical_options_by_entity(options_by_entity)
    x: dict[str, list[Any]] = {}
    for entity_id, options in canonical_options.items():
        x[entity_id] = []
        for j, _option in enumerate(options):
            x[entity_id].append(solver.BoolVar(f"x_{entity_id}_{j}"))

    entity_groups = _entity_period_groups(canonical_options)
    N = fixed_action_count
    if constrain_count:
        solver.Add(
            sum(var for vars_list in x.values() for var in vars_list) == fixed_action_count
        )

    def _scaled_terms_decimal(
        members: Sequence[tuple[Any, Decimal]],
        rhs_value: Decimal,
    ) -> tuple[list[int], int] | None:
        try:
            *coeffs, integer_rhs = _scaled_integer_values_decimal(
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
        return list(coeffs), integer_rhs

    def _scaled_terms(
        members: Sequence[tuple[Any, float]],
        rhs_value: float,
    ) -> tuple[list[int], int] | None:
        return _scaled_terms_decimal(
            [(var, _decimal_value(val)) for var, val in members],
            _decimal_value(rhs_value),
        )

    is_multiperiod = _is_multiperiod_domain(canonical_options)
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
        if _is_candidate_entity_options(canonical_options[entity_id]):
            for period_idx, (_period_key, members) in enumerate(period_groups):
                prior_open_vars = [
                    x[entity_id][j]
                    for prev_idx in range(period_idx)
                    for j, opt in period_groups[prev_idx][1]
                    if opt.action is NetworkAction.OPEN
                ]
                post_open_vars = [
                    x[entity_id][j]
                    for j, opt in members
                    if _requires_prior_open_for_candidate(opt, is_multiperiod=is_multiperiod)
                ]
                if post_open_vars:
                    solver.Add(sum(post_open_vars) <= sum(prior_open_vars))
                defer_vars = [
                    x[entity_id][j]
                    for j, opt in members
                    if _is_candidate_defer_option(opt)
                ]
                if defer_vars and prior_open_vars:
                    solver.Add(sum(defer_vars) + sum(prior_open_vars) <= 1)

    global_periods = _global_ordered_periods(canonical_options)
    period_to_idx = {pk: idx for idx, pk in enumerate(global_periods)}
    site_occ_terms: defaultdict[tuple[int, str], list[Any]] = defaultdict(list)
    for entity_id, period_groups in entity_groups.items():
        entity_is_candidate = _is_candidate_entity_options(canonical_options[entity_id])
        site_ids = _entity_reachable_sites(entity_id, canonical_options[entity_id])
        entity_period_map = {pk: members for pk, members in period_groups}
        first_p_idx = period_to_idx[period_groups[0][0]]
        at_site: dict[tuple[int, str], Any] = {
            (p_idx, s): solver.BoolVar(f"at_site_{entity_id}_{p_idx}_{s}")
            for p_idx in range(len(global_periods))
            for s in site_ids
        }
        for s in site_ids:
            for p_idx in range(first_p_idx):
                solver.Add(at_site[(p_idx, s)] == 0)
            solver.Add(
                at_site[(first_p_idx, s)]
                == (1 if (not entity_is_candidate and s == entity_id.strip()) else 0)
            )
        for p_idx, pk in enumerate(global_periods):
            members = entity_period_map.get(pk, ())
            if constraints.lease_constraint_active:
                for j, opt in members:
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
                            solver.Add(x[entity_id][j] <= at_site[(p_idx, src)])
                        else:
                            solver.Add(x[entity_id][j] == 0)
            leave_all = [
                x[entity_id][j]
                for j, opt in members
                if opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}
            ]
            leave_expr = sum(leave_all) if leave_all else 0
            for s in site_ids:
                enter_s = [
                    x[entity_id][j]
                    for j, opt in members
                    if opt.action in {NetworkAction.OPEN, NetworkAction.MOVE}
                    and _occupied_destination_site_id(opt) == s
                ]
                if enter_s:
                    enter_expr = sum(enter_s)
                    occ_var = solver.BoolVar(f"occ_{entity_id}_{p_idx}_{s}")
                    solver.Add(occ_var >= at_site[(p_idx, s)])
                    solver.Add(occ_var >= enter_expr)
                    site_occ_terms[(p_idx, s)].append(occ_var)
                else:
                    enter_expr = 0
                    site_occ_terms[(p_idx, s)].append(at_site[(p_idx, s)])
                if p_idx >= first_p_idx and p_idx + 1 < len(global_periods):
                    if members:
                        solver.Add(at_site[(p_idx + 1, s)] >= enter_expr)
                        solver.Add(at_site[(p_idx + 1, s)] <= 1 - leave_expr + enter_expr)
                        solver.Add(at_site[(p_idx + 1, s)] <= at_site[(p_idx, s)] + enter_expr)
                        solver.Add(at_site[(p_idx + 1, s)] >= at_site[(p_idx, s)] - leave_expr)
                    else:
                        solver.Add(at_site[(p_idx + 1, s)] == at_site[(p_idx, s)])

    for (_p_idx, _s), terms in sorted(site_occ_terms.items()):
        if len(terms) > 1:
            solver.Add(sum(terms) <= 1)

    if constraints.lease_constraint_active and len(global_periods) > 1:
        lease_use_vars: defaultdict[tuple[int, str], list[Any]] = defaultdict(list)
        lease_term_vars: defaultdict[tuple[int, str], list[Any]] = defaultdict(list)
        lease_sites: set[str] = set()
        for entity_id, period_groups in entity_groups.items():
            for pk, members in period_groups:
                p_idx = period_to_idx[pk]
                for j, opt in members:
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
                        lease_use_vars[(p_idx, src)].append(x[entity_id][j])
                        if opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}:
                            lease_term_vars[(p_idx, src)].append(x[entity_id][j])
        for site in sorted(lease_sites):
            for prev_p in range(len(global_periods)):
                term_vars = lease_term_vars.get((prev_p, site))
                if not term_vars:
                    continue
                for next_p in range(prev_p + 1, len(global_periods)):
                    use_vars = lease_use_vars.get((next_p, site))
                    if use_vars:
                        solver.Add(sum(term_vars) + sum(use_vars) <= 1)

    # 2. Budget & per-period budget constraints (exact scaled integer coefficients)
    for period_key, ceiling in (
        (None, constraints.max_budget),
        *sorted(
            constraints.max_budget_by_period.items(),
            key=lambda item: _period_sort_key(item[0]),
        ),
    ):
        members = [
            (x[entity_id][j], _effective_budget_cost(option, constraints))
            for entity_id, options in canonical_options.items()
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
        for entity_id, options in canonical_options.items():
            for j, option in enumerate(options):
                if not _option_is_lease_admissible(option, constraints):
                    solver.Add(x[entity_id][j] == 0)

    # 2c. Destination site single-occupancy mutual exclusion
    for _site_id, members in _destination_site_option_groups(canonical_options).items():
        solver.Add(sum(x[entity_id][j] for entity_id, j in members) <= 1)

    # 3. Min expected gross margin
    if constraints.min_expected_gross_margin is not None:
        members = [
            (x[entity_id][j], float(option.expected_gross_margin))
            for entity_id, options in canonical_options.items()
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
            for options in canonical_options.values()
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
                for entity_id, options in canonical_options.items()
                for j, option in enumerate(options)
            )
            >= constraints.min_capacity_delta
        )

    # 5. Max average risk (exact scaled integer coefficients over selected actions)
    if constraints.max_average_risk is not None and N:
        max_risk_dec = _decimal_value(constraints.max_average_risk)
        risk_members = [
            (x[entity_id][j], _decimal_value(option.risk_score) - max_risk_dec)
            for entity_id, options in canonical_options.items()
            for j, option in enumerate(options)
        ]
        scaled_risk = _scaled_terms_decimal(risk_members, Decimal("0"))
        if scaled_risk is None:
            return "unproven", None
        risk_coeffs, integer_risk_ceiling = scaled_risk
        solver.Add(
            sum(
                var * float(coeff)
                for (var, _val), coeff in zip(risk_members, risk_coeffs, strict=True)
            )
            <= float(integer_risk_ceiling)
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
            _require_declared_resource(canonical_options, attribute, label)
        for period_key, ceiling in (
            (None, cap),
            *sorted(period_caps.items(), key=lambda item: _period_sort_key(item[0])),
        ):
            if ceiling is None:
                continue
            members = [
                (x[entity_id][j], float(getattr(option, attribute)))
                for entity_id, options in canonical_options.items()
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
        _require_declared_resource(canonical_options, "coverage_delta", "min_coverage_delta")
        members = [
            (x[entity_id][j], float(option.coverage_delta))
            for entity_id, options in canonical_options.items()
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
        _require_open_options_declare_zone(canonical_options)
        zones = {
            option.dilution_zone_id
            for options in canonical_options.values()
            for option in options
            if option.action is NetworkAction.OPEN
        }
        for zone in sorted(zones):
            solver.Add(
                sum(
                    x[entity_id][j]
                    for entity_id, options in canonical_options.items()
                    for j, option in enumerate(options)
                    if option.action is NetworkAction.OPEN
                    and option.dilution_zone_id == zone
                )
                <= constraints.max_open_per_dilution_zone
            )

    # 9. Action count constraints
    for action, minimum in sorted(
        constraints.min_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        solver.Add(
            sum(
                x[entity_id][j]
                for entity_id, options in canonical_options.items()
                for j, option in enumerate(options)
                if option.action == action
            )
            >= minimum
        )

    for action, maximum in sorted(
        constraints.max_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        solver.Add(
            sum(
                x[entity_id][j]
                for entity_id, options in canonical_options.items()
                for j, option in enumerate(options)
                if option.action == action
            )
            <= maximum
        )

    # Objective
    objective = solver.Objective()
    obj_vars: list[Any] = []
    obj_decs: list[Decimal] = []
    for entity_id, options in canonical_options.items():
        for j, option in enumerate(options):
            coef_dec = (
                _decimal_value(option.expected_gross_margin) * Decimal(N)
                - _decimal_value(risk_penalty) * _decimal_value(option.risk_score)
            )
            obj_vars.append(x[entity_id][j])
            obj_decs.append(coef_dec)
    scaled_obj: tuple[int, ...] | None = None
    try:
        candidate_scaled = _scaled_integer_values_decimal(obj_decs)
        if exact_int_limit is None or sum(abs(c) for c in candidate_scaled) < exact_int_limit:
            scaled_obj = candidate_scaled
    except ValueError:
        scaled_obj = None
    if scaled_obj is not None:
        for var, int_coeff in zip(obj_vars, scaled_obj, strict=True):
            objective.SetCoefficient(var, float(int_coeff))
    else:
        for var, coef_dec in zip(obj_vars, obj_decs, strict=True):
            objective.SetCoefficient(var, float(coef_dec / Decimal(N) if N else coef_dec))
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
                for entity_id, options in canonical_options.items()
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
    _require_declared_constraint_inputs(options_by_entity, constraints)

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
        ordered = _rank_feasible_candidates(
            candidates,
            risk_penalty=risk_penalty,
        )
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
        ),
        risk_penalty=risk_penalty,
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
    _require_declared_constraint_inputs(options_by_entity, constraints)
    if not options_by_entity or any(not options for options in options_by_entity.values()):
        return []

    filtered = _filter_options_for_search(options_by_entity, constraints)
    if any(not options for options in filtered.values()):
        return []

    candidates: list[NetworkPlanCandidate] = []
    entities = sorted(options_by_entity)
    trajectories_by_entity: list[list[tuple[ActionOption, ...]]] = []
    combinations = 1
    is_multiperiod = _is_multiperiod_domain(options_by_entity)
    for entity in entities:
        trajs = _entity_trajectories(
            filtered[entity],
            full_options=options_by_entity[entity],
            max_trajectories=MAX_INDEPENDENT_DECISION_COMBINATIONS,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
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
        candidate = _candidate_from_selected(
            selected, constraints, risk_penalty, options_by_entity=options_by_entity,
        )
        if _is_feasible(candidate, constraints, options_by_entity=options_by_entity):
            candidates.append(candidate)
    return candidates


def _rank_feasible_candidates(
    candidates: list[NetworkPlanCandidate],
    *,
    risk_penalty: float | None = None,
) -> list[NetworkPlanCandidate]:
    """Return one deterministic ordering for independently enumerated plans."""
    return sorted(
        candidates,
        key=lambda item: _candidate_rank_key(item, risk_penalty=risk_penalty),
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
            elif (
                is_multiperiod
                and _entity_has_valid_trajectory(
                    options,
                    full_options=options,
                    constraints=None,
                    is_multiperiod=is_multiperiod,
                )
                and not _entity_has_valid_trajectory(
                    admissible_by_entity[entity],
                    full_options=options,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
                )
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
                    eval_options_by_entity[entity],
                    full_options=options,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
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
    forced_site_uses: defaultdict[str, int] = defaultdict(int)
    forced_site_entities: defaultdict[str, list[str]] = defaultdict(list)
    for entity_id, options in sorted(eval_options_by_entity.items()):
        if not options or not _entity_has_valid_trajectory(
            options,
            full_options=options_by_entity[entity_id],
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        ):
            continue
        candidate_sites = sorted(
            {
                site
                for opt in options
                for site in (_occupied_destination_site_id(opt),)
                if site is not None
            }
        )
        for site_id in candidate_sites:
            min_uses = int(
                _entity_trajectory_dp_bound(
                    options,
                    options_by_entity[entity_id],
                    metric=lambda opt, target=site_id: (
                        Decimal("1") if _occupied_destination_site_id(opt) == target else Decimal("0")
                    ),
                    take_max=False,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
                )
                or 0
            )
            if min_uses > 0:
                forced_site_uses[site_id] += min_uses
                forced_site_entities[site_id].append(entity_id)
    for site_id, total_uses in sorted(forced_site_uses.items()):
        if total_uses > 1:
            entities = tuple(sorted(forced_site_entities[site_id]))
            impact = (
                f"entity {entities[0]} is forced to occupy physical destination site {site_id} multiple times across periods"
                if len(entities) == 1
                else f"multiple entities are forced to occupy physical destination site {site_id}"
            )
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="destination_site_exclusivity",
                    affected_stores=entities,
                    required_relaxation=(
                        f"assign at most one OPEN or MOVE action to destination site {site_id}"
                    ),
                    business_impact=impact,
                    suggested_action=(
                        "allow deferring candidate OPEN or assign distinct destination sites for MOVE"
                    ),
                )
            )

    diagnosed_site_conflict_entities: set[tuple[str, ...]] = {
        tuple(sorted(forced_site_entities[site_id]))
        for site_id, total_uses in forced_site_uses.items()
        if total_uses > 1
    }
    global_periods = _global_ordered_periods(options_by_entity)
    forced_period_site_entities: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for entity_id, options in sorted(eval_options_by_entity.items()):
        if not options or not _entity_has_valid_trajectory(
            options,
            full_options=options_by_entity[entity_id],
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        ):
            continue
        for pk, site_id in _entity_forced_site_periods(
            options,
            options_by_entity[entity_id],
            global_periods=global_periods,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        ):
            forced_period_site_entities[(pk, site_id)].add(entity_id)
    for (pk, site_id), entity_set in sorted(forced_period_site_entities.items()):
        if len(entity_set) > 1:
            entities = tuple(sorted(entity_set))
            if entities in diagnosed_site_conflict_entities:
                continue
            diagnosed_site_conflict_entities.add(entities)
            period_label = pk or "single-period"
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="destination_site_exclusivity",
                    affected_stores=entities,
                    required_relaxation=(
                        f"avoid concurrent physical occupancy of site {site_id} in {period_label}"
                    ),
                    business_impact=(
                        f"multiple entities occupy physical site {site_id} concurrently in {period_label}"
                    ),
                    suggested_action=(
                        "prevent relocating onto an occupied store site or allow exiting/deferring"
                    ),
                )
            )

    diagnosed_terminated_lease_sites: set[str] = set()
    if constraints.lease_constraint_active and len(global_periods) > 1:
        valid_entities = {
            entity_id: opts
            for entity_id, opts in sorted(eval_options_by_entity.items())
            if opts
            and _entity_has_valid_trajectory(
                opts,
                full_options=options_by_entity[entity_id],
                constraints=constraints,
                is_multiperiod=is_multiperiod,
            )
        }
        term_sites_by_entity: dict[str, set[str]] = {}
        use_sites_by_entity: dict[str, set[str]] = {}
        for entity_id, opts in valid_entities.items():
            term_sites_by_entity[entity_id] = {
                src
                for opt in opts
                if opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}
                and not _is_candidate_defer_option(opt)
                for src in (_lease_source_site_id(opt),)
                if src is not None
            }
            use_sites_by_entity[entity_id] = {
                src
                for opt in opts
                if opt.action
                in {
                    NetworkAction.KEEP,
                    NetworkAction.IMPROVE,
                    NetworkAction.MOVE,
                    NetworkAction.EXIT,
                }
                and not _is_candidate_defer_option(opt)
                for src in (_lease_source_site_id(opt),)
                if src is not None
            }
        candidate_lease_sites = sorted(
            {s for sites in term_sites_by_entity.values() for s in sites}
            & {s for sites in use_sites_by_entity.values() for s in sites}
        )
        period_to_idx = {pk: idx for idx, pk in enumerate(global_periods)}
        for site_id in candidate_lease_sites:
            for p_idx in range(1, len(global_periods)):
                pk = global_periods[p_idx]
                forced_term_entities = {
                    entity_id
                    for entity_id, opts in valid_entities.items()
                    if site_id in term_sites_by_entity[entity_id]
                    and (
                        _entity_trajectory_dp_bound(
                            opts,
                            options_by_entity[entity_id],
                            metric=lambda opt, target_site=site_id, cutoff=p_idx: (
                                1.0
                                if period_to_idx.get(_normalized_period_key(opt.period_key), -1) < cutoff
                                and opt.action in {NetworkAction.EXIT, NetworkAction.MOVE}
                                and not _is_candidate_defer_option(opt)
                                and _lease_source_site_id(opt) == target_site
                                else 0.0
                            ),
                            take_max=False,
                            constraints=constraints,
                            is_multiperiod=is_multiperiod,
                        )
                        or Decimal("0")
                    )
                    >= Decimal("1")
                }
                if not forced_term_entities:
                    continue
                forced_use_entities = {
                    entity_id
                    for entity_id, opts in valid_entities.items()
                    if site_id in use_sites_by_entity[entity_id]
                    and (
                        _entity_trajectory_dp_bound(
                            opts,
                            options_by_entity[entity_id],
                            metric=lambda opt, target_site=site_id, target_pk=pk: (
                                1.0
                                if _normalized_period_key(opt.period_key) == target_pk
                                and opt.action
                                in {
                                    NetworkAction.KEEP,
                                    NetworkAction.IMPROVE,
                                    NetworkAction.MOVE,
                                    NetworkAction.EXIT,
                                }
                                and not _is_candidate_defer_option(opt)
                                and _lease_source_site_id(opt) == target_site
                                else 0.0
                            ),
                            take_max=False,
                            constraints=constraints,
                            is_multiperiod=is_multiperiod,
                        )
                        or Decimal("0")
                    )
                    >= Decimal("1")
                }
                if forced_use_entities:
                    diagnosed_terminated_lease_sites.add(site_id)
                    diagnostics.append(
                        InfeasibilityDiagnosis(
                            violated_constraint="DIAG_LEASE_TERMINATED_REUSE",
                            affected_stores=tuple(sorted(forced_term_entities | forced_use_entities)),
                            required_relaxation=(
                                f"avoid reusing terminated store lease at site {site_id} in {pk} "
                                "or provide a new admissible candidate lease"
                            ),
                            business_impact=(
                                f"store lease for site {site_id} was already terminated prior to {pk}, "
                                f"so continuing operation or repeating EXIT in {pk} is infeasible"
                            ),
                            suggested_action=(
                                f"prevent operating or exiting on terminated lease {site_id} in {pk}"
                            ),
                        )
                    )
                    break

    if is_multiperiod:
        min_budget = _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: _effective_budget_cost(option, constraints),
            take_max=False,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        )
        min_base_budget = _sum_trajectory_bound(
            eval_options_by_entity,
            options_by_entity,
            metric=lambda option: _base_budget_cost(option, constraints),
            take_max=False,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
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
    has_action_policy = bool(constraints.min_action_counts or constraints.max_action_counts)

    def _append_search_limit_diagnosis(reason: str) -> None:
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint="diagnostic_search_limit",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=reason,
                business_impact=(
                    "required-action, joint-resource, and destination-conflict diagnosis is incomplete; "
                    "this is not a proof of a business constraint violation"
                    if has_action_policy
                    else "joint-resource and destination-conflict diagnosis is incomplete; "
                    "this is not a proof of a business constraint violation"
                ),
                suggested_action=(
                    "reduce scenario size to obtain exhaustive required-action and joint-constraint diagnostics"
                    if has_action_policy
                    else "reduce scenario size to obtain exhaustive joint-constraint diagnostics"
                ),
            )
        )

    try:
        floors = _required_action_policy_floors(
            eval_options_by_entity, constraints, full_options_by_entity=options_by_entity
        )
    except _IndependentSearchLimit as exc:
        floors = _RequiredActionPolicyFloors()
        _append_search_limit_diagnosis(str(exc))
    else:
        if floors.search_limit_reason is not None:
            _append_search_limit_diagnosis(floors.search_limit_reason)
    if floors.site_conflict_only:
        contested_entities = sorted(
            {
                entity_id
                for members in _destination_site_option_groups(eval_options_by_entity).values()
                for entity_id, _index in members
            }
        )
        affected_conflict_entities = (
            floors.site_conflict_entities
            or tuple(contested_entities or sorted(options_by_entity))
        )
        if affected_conflict_entities not in diagnosed_site_conflict_entities:
            diagnosed_site_conflict_entities.add(affected_conflict_entities)
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="destination_site_exclusivity",
                    affected_stores=affected_conflict_entities,
                    required_relaxation=(
                        "relax min_action_counts or avoid concurrent physical site occupancy across OPEN/MOVE/operating stores"
                        if has_action_policy
                        else "avoid concurrent physical site occupancy across OPEN/MOVE/operating stores"
                    ),
                    business_impact=(
                        "required action counts can only be met by double-occupying a physical site"
                        if has_action_policy
                        else "every complete trajectory double-occupies a physical site"
                    ),
                    suggested_action=(
                        "add another candidate site, remap MOVE destination, or relax min_action_counts"
                        if has_action_policy
                        else "add another candidate site or remap MOVE destination"
                    ),
                )
            )
    if floors.lease_reuse_conflict_only:
        unreported_sites = tuple(
            site
            for site in floors.lease_reuse_conflict_sites
            if site not in diagnosed_terminated_lease_sites
        )
        if unreported_sites or not diagnosed_terminated_lease_sites:
            sites_label = ", ".join(unreported_sites or floors.lease_reuse_conflict_sites) or "store_lease"
            periods_label = ", ".join(floors.lease_reuse_conflict_periods) or "later periods"
            diagnostics.append(
                InfeasibilityDiagnosis(
                    violated_constraint="DIAG_LEASE_TERMINATED_REUSE",
                    affected_stores=floors.lease_reuse_conflict_entities or tuple(sorted(options_by_entity)),
                    required_relaxation=(
                        f"relax min_action_counts or avoid reusing terminated store lease(s) "
                        f"({sites_label}) in {periods_label}"
                        if has_action_policy
                        else f"avoid reusing terminated store lease(s) ({sites_label}) in {periods_label}"
                    ),
                    business_impact=(
                        f"required action counts force reusing store lease(s) ({sites_label}) in "
                        f"{periods_label} after prior EXIT/MOVE termination"
                        if has_action_policy
                        else f"every complete trajectory reuses store lease(s) ({sites_label}) in "
                        f"{periods_label} after prior EXIT/MOVE termination"
                    ),
                    suggested_action=(
                        "relax min_action_counts, avoid terminating the lease early, or remove "
                        "post-termination actions on the terminated lease"
                        if has_action_policy
                        else "avoid terminating the lease early or remove post-termination actions on the terminated lease"
                    ),
                )
            )
    budget_floor = floors.min_effective_budget if floors.min_effective_budget is not None else min_budget
    base_budget_floor = (
        floors.min_base_budget
        if floors.min_base_budget is not None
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

    for label, cap_map, attr_name, metric in (
        (
            "max_budget_by_period",
            constraints.max_budget_by_period,
            None,
            lambda option: _effective_budget_cost(option, constraints),
        ),
        (
            "max_construction_days_by_period",
            constraints.max_construction_days_by_period,
            "construction_days",
            lambda option: float(option.construction_days or 0.0),
        ),
        (
            "max_equipment_units_by_period",
            constraints.max_equipment_units_by_period,
            "equipment_units",
            lambda option: float(option.equipment_units or 0.0),
        ),
        (
            "max_labour_headcount_by_period",
            constraints.max_labour_headcount_by_period,
            "labour_headcount",
            lambda option: float(option.labour_headcount or 0.0),
        ),
    ):
        for period_key, period_cap in sorted(cap_map.items()):
            period_min = _sum_period_min_floor(
                eval_options_by_entity,
                options_by_entity,
                period_key=period_key,
                metric=metric,
                constraints=constraints,
                is_multiperiod=is_multiperiod,
            )
            req_period_min = (
                floors.min_period_budget.get(period_key)
                if attr_name is None
                else floors.min_period_resource.get((attr_name, period_key))
            )
            if req_period_min is not None:
                period_min = max(period_min, req_period_min)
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
                constraints=constraints,
                is_multiperiod=is_multiperiod,
            )
            if is_multiperiod
            else _min_sum_metric(
                eval_options_by_entity,
                lambda option, attr=attribute: float(getattr(option, attr)),
            )
        )
        req_res_min = floors.min_resource.get(attribute)
        if req_res_min is not None:
            min_resource = max(min_resource, req_res_min)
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

    diagnosed_resource_caps = {diagnosis.violated_constraint for diagnosis in diagnostics}
    if "DIAG_BUDGET_EXCEEDED_BY_LEASE_PENALTY" in diagnosed_resource_caps:
        # The existing budget owner distinguishes base CapEx from a measured
        # lease surcharge. Do not relabel that same proven overrun as CapEx.
        diagnosed_resource_caps.add("max_budget")
    if floors.joint_resource_conflicts and not set(floors.joint_resource_conflicts).issubset(diagnosed_resource_caps):
        conflicts = ", ".join(floors.joint_resource_conflicts)
        policy_parts = [
            f"min_action_counts.{action.value}={minimum}"
            for action, minimum in sorted(constraints.min_action_counts.items(), key=lambda item: item[0].value)
        ] + [
            f"max_action_counts.{action.value}={maximum}"
            for action, maximum in sorted(constraints.max_action_counts.items(), key=lambda item: item[0].value)
        ]
        families = {label.split(".", 1)[0] for label in floors.joint_resource_conflicts}
        if policy_parts and not floors.joint_conflicts_independent_of_action_policy:
            required_relaxation = (
                f"relax resource caps ({conflicts}) or action requirements ({', '.join(policy_parts)})"
            )
            business_impact = (
                f"every complete trajectory satisfying {', '.join(policy_parts)} violates at least one of "
                f"{conflicts}; different trajectories may violate different caps, with no jointly feasible portfolio"
            )
            suggested_action = (
                "inspect these resource/period conflicts together; this is not a minimal conflict core or a sufficient relaxation"
            )
        elif is_multiperiod:
            required_relaxation = f"relax at least one of the conflicting resource caps ({conflicts})"
            business_impact = (
                f"every complete state/EXIT-continuous trajectory violates at least one of {conflicts}; "
                "different trajectories may violate different period/resource caps, with no jointly feasible portfolio"
            )
            suggested_action = (
                "inspect these period/resource caps and EXIT/state continuity trajectories together; "
                "this is not a minimal conflict core or a sufficient relaxation"
            )
        else:
            required_relaxation = f"relax at least one of the conflicting resource caps ({conflicts})"
            business_impact = (
                f"every complete portfolio violates at least one of {conflicts}; "
                "different choices may violate different resource caps, with no jointly feasible portfolio"
            )
            suggested_action = (
                "inspect these resource cap conflicts together; this is not a minimal conflict core or a sufficient relaxation"
            )
        diagnostics.append(
            InfeasibilityDiagnosis(
                violated_constraint=next(iter(families)) if len(families) == 1 else "joint_resource_caps",
                affected_stores=tuple(sorted(options_by_entity)),
                required_relaxation=required_relaxation,
                business_impact=business_impact,
                suggested_action=suggested_action,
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
                constraints=constraints,
                is_multiperiod=is_multiperiod,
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
            constraints=constraints,
            is_multiperiod=is_multiperiod,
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
            constraints=constraints,
            is_multiperiod=is_multiperiod,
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

    if constraints.max_average_risk is not None:
        max_risk_dec = _decimal_value(constraints.max_average_risk)
        min_risk_excess = (
            _sum_trajectory_bound(
                eval_options_by_entity,
                options_by_entity,
                metric=lambda option: _decimal_value(option.risk_score) - max_risk_dec,
                take_max=False,
                constraints=constraints,
                is_multiperiod=is_multiperiod,
            )
            if is_multiperiod
            else sum(
                (
                    min(_decimal_value(option.risk_score) - max_risk_dec for option in options)
                    for options in eval_options_by_entity.values()
                    if options
                ),
                Decimal("0"),
            )
        )
        if min_risk_excess > Decimal("0"):
            max_selected = (
                int(
                    _sum_trajectory_bound(
                        eval_options_by_entity,
                        options_by_entity,
                        metric=lambda _option: Decimal("1"),
                        take_max=True,
                        constraints=constraints,
                        is_multiperiod=is_multiperiod,
                    )
                )
                if is_multiperiod
                else sum(1 for options in eval_options_by_entity.values() if options)
            )
            if max_selected > 0:
                risk_gap = min_risk_excess / Decimal(max_selected)
                diagnostics.append(
                    InfeasibilityDiagnosis(
                        violated_constraint="max_average_risk",
                        affected_stores=tuple(sorted(options_by_entity)),
                        required_relaxation=f"raise risk ceiling by at least {round(float(risk_gap), 6)}",
                        business_impact="every complete action portfolio exceeds the average risk threshold",
                        suggested_action="increase max_average_risk or add lower-risk action options",
                    )
                )

    for action, minimum in sorted(
        constraints.min_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        available = (
            int(
                _sum_trajectory_bound(
                    eval_options_by_entity,
                    options_by_entity,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=True,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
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

    for action, maximum in sorted(
        constraints.max_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        forced = (
            int(
                _sum_trajectory_bound(
                    eval_options_by_entity,
                    options_by_entity,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=False,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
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

    if constraints.max_open_per_dilution_zone is not None:
        zone_limit = constraints.max_open_per_dilution_zone
        zones = sorted(
            {
                opt.dilution_zone_id
                for opts in eval_options_by_entity.values()
                for opt in opts
                if opt.action is NetworkAction.OPEN and opt.dilution_zone_id
            }
        )
        zone_diagnosed = False
        for zone in zones:
            forced_zone_opens = 0
            affected_zone_entities: list[str] = []
            for entity_id, options in sorted(eval_options_by_entity.items()):
                if not options:
                    continue
                if is_multiperiod:
                    min_opens = _entity_trajectory_dp_bound(
                        options,
                        options_by_entity[entity_id],
                        metric=lambda opt, target=zone: (
                            Decimal("1")
                            if opt.action is NetworkAction.OPEN and opt.dilution_zone_id == target
                            else Decimal("0")
                        ),
                        take_max=False,
                        constraints=constraints,
                        is_multiperiod=is_multiperiod,
                    )
                    entity_min = int(min_opens) if min_opens is not None else 0
                else:
                    entity_min = (
                        1
                        if all(
                            opt.action is NetworkAction.OPEN and opt.dilution_zone_id == zone
                            for opt in options
                        )
                        else 0
                    )
                if entity_min > 0:
                    forced_zone_opens += entity_min
                    affected_zone_entities.append(entity_id)
            if forced_zone_opens > zone_limit:
                zone_diagnosed = True
                diagnostics.append(
                    InfeasibilityDiagnosis(
                        violated_constraint=f"max_open_per_dilution_zone.{zone}",
                        affected_stores=tuple(sorted(affected_zone_entities)),
                        required_relaxation=(
                            f"raise max_open_per_dilution_zone for catchment {zone} by at least "
                            f"{forced_zone_opens - zone_limit}"
                        ),
                        business_impact=(
                            f"forced OPEN actions in dilution zone {zone} ({forced_zone_opens}) "
                            f"exceed max_open_per_dilution_zone ({zone_limit})"
                        ),
                        suggested_action=(
                            f"allow deferring candidate OPEN in zone {zone} or raise max_open_per_dilution_zone"
                        ),
                    )
                )
        if zone_limit <= 0 and not zone_diagnosed:
            total_forced_opens = 0
            affected_open_entities: list[str] = []
            for entity_id, options in sorted(eval_options_by_entity.items()):
                if not options:
                    continue
                if is_multiperiod:
                    min_opens = _entity_trajectory_dp_bound(
                        options,
                        options_by_entity[entity_id],
                        metric=lambda opt: (
                            Decimal("1") if opt.action is NetworkAction.OPEN else Decimal("0")
                        ),
                        take_max=False,
                        constraints=constraints,
                        is_multiperiod=is_multiperiod,
                    )
                    entity_min = int(min_opens) if min_opens is not None else 0
                else:
                    entity_min = 1 if all(opt.action is NetworkAction.OPEN for opt in options) else 0
                if entity_min > 0:
                    total_forced_opens += entity_min
                    affected_open_entities.append(entity_id)
            if total_forced_opens > zone_limit:
                diagnostics.append(
                    InfeasibilityDiagnosis(
                        violated_constraint="max_open_per_dilution_zone",
                        affected_stores=tuple(sorted(affected_open_entities)),
                        required_relaxation=(
                            f"raise max_open_per_dilution_zone by at least {total_forced_opens - zone_limit}"
                        ),
                        business_impact="forced OPEN actions exceed max_open_per_dilution_zone",
                        suggested_action="allow deferring candidate OPEN or raise max_open_per_dilution_zone",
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
    if _has_state_continuity_violation(
        candidate.actions, options_by_entity, constraints=constraints
    ):
        return False
    if _has_destination_site_conflict(candidate.actions):
        return False
    if _has_physical_site_occupancy_conflict(candidate.actions, options_by_entity):
        return False
    if _has_terminated_store_lease_reuse(
        candidate.actions, options_by_entity, constraints=constraints
    ):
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
    if constraints.max_average_risk is not None:
        divisor = len(candidate.actions)
        if (
            divisor
            and _decimal_sum([action_option.risk_score for action_option in candidate.actions])
            > _decimal_value(constraints.max_average_risk) * Decimal(divisor)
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
    for period_key, period_cap in sorted(
        constraints.max_budget_by_period.items(),
        key=lambda item: _period_sort_key(item[0]),
    ):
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
    for action, minimum in sorted(
        constraints.min_action_counts.items(),
        key=lambda item: item[0].value,
    ):
        if counts.get(action, 0) == minimum:
            bindings.append(f"min_action_counts.{action.value}")
    for action, maximum in sorted(
        constraints.max_action_counts.items(),
        key=lambda item: item[0].value,
    ):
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
    canonical = _canonical_options_by_entity(options_by_entity)
    _validate_option_domain(canonical)
    payload = {
        "entities": list(canonical.keys()),
        "options": {
            k: [opt.to_dict() for opt in options]
            for k, options in canonical.items()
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
    """Reject action-only identities, whitespace ambiguity, or inconsistent period_key declarations.

    Every entity's identity is checked before any rule that postdates persisted
    scenarios, so ``OptionDomainContractError`` always means "consistent, but
    under an earlier contract" and never stands in for a corrupt domain.
    """
    repeats_action = _validate_option_identities(options_by_entity)
    try:
        _validate_current_domain_rules(options_by_entity)
    except OptionDomainContractError as exc:
        if repeats_action:
            # The contract before these rules allowed one option per action,
            # whatever its period or lease, so it refused this domain too.
            raise ValueError(str(exc)) from exc
        raise


def _validate_option_identities(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
) -> bool:
    """Reject mismatched or duplicate options; report whether an entity repeats an action."""
    repeats_action = False
    for entity_id, options in options_by_entity.items():
        seen_by_action: defaultdict[tuple[str, NetworkAction], list[str | None]] = defaultdict(list)
        for option in options:
            if option.entity_id != entity_id:
                raise ValueError(
                    f"option entity_id {option.entity_id!r} does not match domain {entity_id!r}"
                )
            period = _normalized_period_key(option.period_key)
            lease_source = (
                _lease_source_site_id(option)
                if option.lease_admissibility is not None
                else None
            )
            prior_sources = seen_by_action[(period, option.action)]
            if prior_sources and (
                lease_source is None
                or any(src is None for src in prior_sources)
                or lease_source in prior_sources
            ):
                if not period:
                    raise ValueError(
                        "duplicate (entity_id, action) option identity: "
                        f"({entity_id!r}, {option.action.value!r})"
                    )
                raise ValueError(
                    "duplicate (entity_id, period_key, action) option identity: "
                    f"({entity_id!r}, {period!r}, {option.action.value!r})"
                )
            prior_sources.append(lease_source)
        if len({option.action for option in options}) < len(options):
            repeats_action = True
    return repeats_action


def _validate_current_domain_rules(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
) -> None:
    """Apply the id and period rules added after scenarios had been persisted."""
    has_blank_period = False
    has_non_blank_period = False
    interval_keys: dict[tuple[Any, Any], str] = {}
    opaque_keys: set[str] = set()
    normalized_entities: dict[str, str] = {}
    for entity_id, options in options_by_entity.items():
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise OptionDomainContractError("entity_id must be a non-empty string")
        if entity_id != entity_id.strip():
            raise OptionDomainContractError(
                f"entity_id {entity_id!r} cannot have leading or trailing whitespace"
            )
        norm_entity = entity_id.strip()
        prior_entity = normalized_entities.setdefault(norm_entity, entity_id)
        if prior_entity != entity_id:
            raise OptionDomainContractError(
                f"entity_id keys {prior_entity!r} and {entity_id!r} collide after normalization"
            )
        for option in options:
            if (
                option.destination_site_id is not None
                and option.destination_site_id != option.destination_site_id.strip()
            ):
                raise OptionDomainContractError(
                    f"destination_site_id {option.destination_site_id!r} cannot have leading or trailing whitespace"
                )
            if option.period_key != "" and not _normalized_period_key(option.period_key):
                raise OptionDomainContractError(
                    f"option period_key for {entity_id!r}:{option.action.value!r} cannot be whitespace-only"
                )
            period = _normalized_period_key(option.period_key)
            if period:
                _validate_period_key_delimiter(period)
                has_non_blank_period = True
                try:
                    interval = parse_planning_horizon(period)
                except ValueError:
                    opaque_keys.add(period)  # Opaque period labels retain lexical contract.
                else:
                    prior_key = interval_keys.setdefault(interval, period)
                    if prior_key != period:
                        raise OptionDomainContractError(
                            f"period_key aliases {prior_key!r} and {period!r} describe the same interval; "
                            "use one period_key consistently across options and caps"
                        )
            else:
                has_blank_period = True
    if has_blank_period and has_non_blank_period:
        raise OptionDomainContractError(
            "mixed blank and non-blank period_key values in scenario options; declare period_key consistently"
        )
    if interval_keys and opaque_keys:
        raise OptionDomainContractError(
            "mixed calendar and opaque period_key values in scenario options; declare period_key consistently"
        )
    ordered_intervals = sorted(interval_keys.items(), key=lambda item: item[0])
    for ((prev_start, prev_end), prev_key), ((curr_start, curr_end), curr_key) in zip(
        ordered_intervals, ordered_intervals[1:], strict=False
    ):
        if curr_start <= prev_end:
            raise OptionDomainContractError(
                f"overlapping period_key intervals {prev_key!r} "
                f"({prev_start.isoformat()}..{prev_end.isoformat()}) and {curr_key!r} "
                f"({curr_start.isoformat()}..{curr_end.isoformat()}); "
                "use disjoint non-overlapping periods"
            )


def _compute_solver_result_hash(solve_result: NetworkPlanSolveResult) -> str:
    return canonical_sha256(solve_result.to_dict())


def _candidate_fields_match(
    actual: NetworkPlanCandidate,
    expected: NetworkPlanCandidate,
) -> bool:
    return (
        actual.actions == expected.actions
        and actual.is_multiperiod == expected.is_multiperiod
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
        solve_result.selected_actions, options_by_entity, constraints=constraints
    ):
        violations.append("selected_actions_continuity_violation")
        selection_integrity_failed = True
    if selection_integrity_failed:
        return list(dict.fromkeys(violations)), None

    sorted_selected = sorted(
        solve_result.selected_actions,
        key=lambda action: (action.entity_id, _period_sort_key(action.period_key)),
    )
    recomputed = _candidate_from_selected(
        sorted_selected,
        constraints,
        risk_penalty,
        options_by_entity=options_by_entity,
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
    return violations, recomputed


def _verify_alternatives_direct(
    *,
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    solve_result: NetworkPlanSolveResult,
    risk_penalty: float,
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
            or _has_state_continuity_violation(
                alternative_selected, options_by_entity, constraints=constraints
            )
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
            options_by_entity=options_by_entity,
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
            violations, recomputed = _verify_feasible_invariants(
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
                        recomputed=recomputed,
                        expected_alternatives=None,
                    )
                )
            return tuple(dict.fromkeys(violations)), recomputed

        assert scip_selected is not None
        scip_candidate = _candidate_from_selected(
            list(scip_selected),
            constraints,
            risk_penalty,
            options_by_entity=options_by_entity,
        )
        if _has_state_continuity_violation(
            scip_selected, options_by_entity, constraints=constraints
        ) or not _is_feasible(
            scip_candidate, constraints, options_by_entity=options_by_entity
        ):
            return ("independent_verification_search_limit",), None

        violations, recomputed = _verify_feasible_invariants(
            options_by_entity=options_by_entity,
            constraints=constraints,
            solve_result=solve_result,
            risk_penalty=risk_penalty,
            expected_solver_version=expected_solver_version,
        )
        if recomputed is None:
            return tuple(dict.fromkeys(violations)), None
        scip_obj_dec = _exact_objective_decimal(scip_candidate.actions, risk_penalty)
        recomputed_obj_dec = _exact_objective_decimal(recomputed.actions, risk_penalty)
        if scip_obj_dec > recomputed_obj_dec + Decimal("1e-9"):
            violations.append("optimality_claim_mismatch")
        elif scip_obj_dec < recomputed_obj_dec - Decimal("1e-6"):
            return ("independent_verification_search_limit",), None
        violations.extend(
            _verify_alternatives_direct(
                options_by_entity=options_by_entity,
                constraints=constraints,
                solve_result=solve_result,
                risk_penalty=risk_penalty,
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

    violations, recomputed = _verify_feasible_invariants(
        options_by_entity=options_by_entity,
        constraints=constraints,
        solve_result=solve_result,
        risk_penalty=risk_penalty,
        expected_solver_version=expected_solver_version,
    )
    if recomputed is None:
        return tuple(dict.fromkeys(violations)), None

    ranked_candidates = _rank_feasible_candidates(
        feasible_candidates,
        risk_penalty=risk_penalty,
    )
    best_objective = ranked_candidates[0].objective_value
    if (
        recomputed.objective_value != best_objective
        or _exact_objective_decimal(recomputed.actions, risk_penalty)
        != _exact_objective_decimal(ranked_candidates[0].actions, risk_penalty)
    ):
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
        baseline_options = []
        missing_matches = []
        extra_keys: list[str] = []
        requested_by_entity: defaultdict[str, dict[str, NetworkAction]] = defaultdict(dict)
        for raw_key, target_action in sorted(baseline.actions_by_entity.items()):
            if RESERVED_PERIOD_KEY_DELIMITER not in raw_key:
                extra_keys.append(raw_key)
                continue
            entity_id, period_key = raw_key.rsplit(RESERVED_PERIOD_KEY_DELIMITER, 1)
            if entity_id not in options_by_entity:
                extra_keys.append(raw_key)
                continue
            norm_period = _normalized_period_key(period_key)
            if norm_period in requested_by_entity[entity_id]:
                missing_matches.append(raw_key)
                continue
            requested_by_entity[entity_id][norm_period] = target_action
        seen_entities = set(requested_by_entity)
        for entity_id, period_actions in sorted(requested_by_entity.items()):
            entity_opts = options_by_entity[entity_id]
            is_candidate = _is_candidate_entity_options(entity_opts)
            active_site: str | None = None if is_candidate else entity_id
            for norm_period in sorted(period_actions, key=_period_sort_key):
                target_action = period_actions[norm_period]
                period_candidates = [
                    opt
                    for opt in entity_opts
                    if opt.action is target_action
                    and _normalized_period_key(opt.period_key) == norm_period
                ]
                matched: ActionOption | None = None
                if len(period_candidates) == 1:
                    matched = period_candidates[0]
                elif period_candidates and constraints.lease_constraint_active:
                    matched = next(
                        (
                            opt
                            for opt in period_candidates
                            if _lease_source_site_id(opt) == active_site
                        ),
                        None,
                    )
                elif period_candidates:
                    matched = period_candidates[0]
                if matched is None:
                    missing_matches.append(f"{entity_id}@{norm_period}")
                else:
                    baseline_options.append(matched)
                    if matched.action is NetworkAction.OPEN:
                        active_site = _occupied_destination_site_id(matched)
                    elif matched.action is NetworkAction.MOVE:
                        dest_site = _occupied_destination_site_id(matched)
                        if dest_site is not None:
                            active_site = dest_site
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
        if missing_matches or _has_state_continuity_violation(
            baseline_options, options_by_entity, constraints=constraints
        ):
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
            baseline_options, constraints, risk_penalty, options_by_entity=options_by_entity,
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

        baseline_candidate = _candidate_from_selected(
            baseline_options, constraints, risk_penalty, options_by_entity=options_by_entity,
        )
        is_feasible = _is_feasible(
            baseline_candidate, constraints, options_by_entity=options_by_entity
        )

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
        for attr, cap, period_caps in (
            ("construction_days", constraints.max_construction_days, constraints.max_construction_days_by_period),
            ("equipment_units", constraints.max_equipment_units, constraints.max_equipment_units_by_period),
            ("labour_headcount", constraints.max_labour_headcount, constraints.max_labour_headcount_by_period),
        ):
            if cap is not None:
                values = [getattr(opt, attr) for opt in baseline_options]
                if any(value is None for value in values) or _decimal_exceeds_cap(values, cap):
                    violations.append(f"max_{attr}")
            for pk, period_cap in sorted(period_caps.items()):
                values = [getattr(opt, attr) for opt in baseline_options if _normalized_period_key(opt.period_key) == pk]
                if any(value is None for value in values) or _decimal_exceeds_cap(values, period_cap):
                    violations.append(f"max_{attr}_by_period.{pk}")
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
            and baseline_options
            and _decimal_sum([opt.risk_score for opt in baseline_options])
            > _decimal_value(constraints.max_average_risk)
            * Decimal(len(baseline_options))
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
        if (
            _has_destination_site_conflict(baseline_options)
            or _has_physical_site_occupancy_conflict(baseline_options, options_by_entity)
        ):
            violations.append("destination_site_exclusivity")
        if _has_terminated_store_lease_reuse(
            baseline_options, options_by_entity, constraints=constraints
        ):
            violations.append("DIAG_LEASE_TERMINATED_REUSE")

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
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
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
    entity_multiperiod = (
        is_multiperiod if is_multiperiod is not None else len(ordered_periods) > 1
    )
    lease_active = bool(constraints is not None and constraints.lease_constraint_active)
    entity_id = full_options[0].entity_id if full_options else ""
    # States: ("unopened", None), ("opened", site_or_none), ("exited", None)
    # Existing stores start in ("opened", entity_id); candidates start in ("unopened", None).
    states: dict[tuple[str, str | None], Decimal] = (
        {("unopened", None): Decimal("0")}
        if is_candidate
        else {("opened", entity_id if lease_active else None): Decimal("0")}
    )
    better = max if take_max else min

    def _update(
        target: dict[tuple[str, str | None], Decimal],
        key: tuple[str, str | None],
        cand: Decimal,
    ) -> None:
        target[key] = better(target[key], cand) if key in target else cand

    for period in ordered_periods:
        next_states: dict[tuple[str, str | None], Decimal] = {}
        if ("exited", None) in states:
            next_states[("exited", None)] = states[("exited", None)]
        for opt in by_period_eval.get(period, ()):
            raw_val = metric(opt)
            val = raw_val if isinstance(raw_val, Decimal) else _decimal_value(raw_val)
            requires_open = is_candidate and _requires_prior_open_for_candidate(
                opt, is_multiperiod=entity_multiperiod
            )
            if opt.action is NetworkAction.OPEN:
                if ("unopened", None) in states:
                    dest_site = _occupied_destination_site_id(opt) if lease_active else None
                    if not lease_active or dest_site is not None:
                        _update(next_states, ("opened", dest_site), states[("unopened", None)] + val)
            elif opt.action is NetworkAction.EXIT:
                for (phase, active_site), prev_val in states.items():
                    if phase == "exited" or (requires_open and phase != "opened"):
                        continue
                    if lease_active and (
                        active_site is None or _lease_source_site_id(opt) != active_site
                    ):
                        continue
                    _update(next_states, ("exited", None), prev_val + val)
            elif is_candidate and _is_candidate_defer_option(opt):
                if ("unopened", None) in states:
                    _update(next_states, ("unopened", None), states[("unopened", None)] + val)
            elif opt.action is NetworkAction.MOVE:
                for (phase, active_site), prev_val in states.items():
                    if phase == "exited" or (requires_open and phase != "opened"):
                        continue
                    if lease_active:
                        dest_site = _occupied_destination_site_id(opt)
                        if (
                            active_site is None
                            or _lease_source_site_id(opt) != active_site
                            or dest_site is None
                        ):
                            continue
                        _update(next_states, (phase, dest_site), prev_val + val)
                    else:
                        _update(next_states, (phase, active_site), prev_val + val)
            else:  # Non-defer KEEP or IMPROVE
                for (phase, active_site), prev_val in states.items():
                    if phase == "exited" or (requires_open and phase != "opened"):
                        continue
                    if lease_active and (
                        active_site is None or _lease_source_site_id(opt) != active_site
                    ):
                        continue
                    _update(next_states, (phase, active_site), prev_val + val)
        states = next_states
        if not states:
            return None
    return better(states.values())


def _entity_has_valid_trajectory(
    eval_options: Sequence[ActionOption],
    *,
    full_options: Sequence[ActionOption],
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
) -> bool:
    return (
        _entity_trajectory_dp_bound(
            eval_options,
            full_options,
            metric=lambda _opt: 0.0,
            take_max=False,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        )
        is not None
    )


def _sum_trajectory_bound(
    eval_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    full_options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    *,
    metric: Callable[[ActionOption], float],
    take_max: bool,
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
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
            constraints=constraints,
            is_multiperiod=is_multiperiod,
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
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
) -> Decimal:
    """Minimum sum across entities in `period_key` (0.0 if entity may exit earlier)."""
    return _sum_trajectory_bound(
        eval_options_by_entity,
        full_options_by_entity,
        metric=lambda opt: (
            float(metric(opt)) if _normalized_period_key(opt.period_key) == period_key else 0.0
        ),
        take_max=False,
        constraints=constraints,
        is_multiperiod=is_multiperiod,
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


@dataclass(frozen=True)
class _RequiredActionPolicyFloors:
    min_effective_budget: Decimal | None = None
    min_base_budget: Decimal | None = None
    min_period_budget: dict[str, Decimal] = field(default_factory=dict)
    min_resource: dict[str, Decimal] = field(default_factory=dict)
    min_period_resource: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    # Union of actual violated resource caps across whole policy-compatible
    # portfolios, only published if NONE meets all resource caps together.
    joint_resource_conflicts: tuple[str, ...] = ()
    joint_conflicts_independent_of_action_policy: bool = False
    search_limit_reason: str | None = None
    site_conflict_only: bool = False
    site_conflict_entities: tuple[str, ...] = ()
    lease_reuse_conflict_only: bool = False
    lease_reuse_conflict_entities: tuple[str, ...] = ()
    lease_reuse_conflict_sites: tuple[str, ...] = ()
    lease_reuse_conflict_periods: tuple[str, ...] = ()


def _entity_forced_site_periods(
    eval_options: Sequence[ActionOption],
    full_options: Sequence[ActionOption],
    *,
    global_periods: tuple[str, ...],
    constraints: NetPlanConstraints | None = None,
    is_multiperiod: bool | None = None,
) -> set[tuple[str, str]]:
    """Return ``(period_key, site_id)`` pairs occupied on every valid trajectory of one entity."""
    by_period_eval: defaultdict[str, list[ActionOption]] = defaultdict(list)
    for opt in eval_options:
        by_period_eval[_normalized_period_key(opt.period_key)].append(opt)
    full_periods = sorted(
        {_normalized_period_key(opt.period_key) for opt in full_options},
        key=_period_sort_key,
    )
    if not full_periods:
        return set()
    period_to_idx = {pk: idx for idx, pk in enumerate(global_periods)}
    first_p_idx = period_to_idx[full_periods[0]]
    is_candidate = _is_candidate_entity_options(full_options)
    entity_multiperiod = (
        is_multiperiod if is_multiperiod is not None else len(full_periods) > 1
    )
    lease_active = bool(constraints is not None and constraints.lease_constraint_active)
    entity_id = full_options[0].entity_id if full_options else ""
    initial_state: tuple[str, str | None] = (
        ("unopened", None) if is_candidate else ("opened", entity_id.strip())
    )

    def _transition(
        state: tuple[str, str | None], opt: ActionOption
    ) -> tuple[tuple[str, str | None], frozenset[str]] | None:
        phase, active_site = state
        if is_candidate and _requires_prior_open_for_candidate(
            opt, is_multiperiod=entity_multiperiod
        ):
            if phase != "opened":
                return None
        if opt.action is NetworkAction.OPEN:
            if phase != "unopened":
                return None
            dest_site = _occupied_destination_site_id(opt)
            if lease_active and dest_site is None:
                return None
            return ("opened", dest_site), frozenset({dest_site} if dest_site else set())
        if opt.action is NetworkAction.EXIT:
            if phase == "exited":
                return None
            if lease_active and (
                active_site is None or _lease_source_site_id(opt) != active_site
            ):
                return None
            return ("exited", None), frozenset({active_site} if active_site else set())
        if is_candidate and _is_candidate_defer_option(opt):
            if phase != "unopened":
                return None
            return ("unopened", None), frozenset()
        if opt.action is NetworkAction.MOVE:
            if phase == "exited":
                return None
            dest_site = _occupied_destination_site_id(opt)
            if lease_active and (
                active_site is None
                or _lease_source_site_id(opt) != active_site
                or dest_site is None
            ):
                return None
            occ = {s for s in (active_site, dest_site) if s}
            return (phase, dest_site), frozenset(occ)
        if phase == "exited":
            return None
        if lease_active and (
            active_site is None or _lease_source_site_id(opt) != active_site
        ):
            return None
        return (phase, active_site), frozenset({active_site} if active_site else set())

    n_periods = len(global_periods)
    full_period_set = set(full_periods)
    forward_states: list[set[tuple[str, str | None]]] = [set() for _ in range(n_periods + 1)]
    forward_states[first_p_idx] = {initial_state}
    edges: list[list[tuple[tuple[str, str | None], tuple[str, str | None], frozenset[str]]]] = [
        [] for _ in range(n_periods)
    ]
    for p_idx in range(first_p_idx, n_periods):
        pk = global_periods[p_idx]
        for state in forward_states[p_idx]:
            if state[0] == "exited":
                edges[p_idx].append((state, state, frozenset()))
                forward_states[p_idx + 1].add(state)
                continue
            if pk not in full_period_set:
                occ = frozenset({state[1]} if state[1] else set())
                edges[p_idx].append((state, state, occ))
                forward_states[p_idx + 1].add(state)
                continue
            for opt in by_period_eval.get(pk, ()):
                step = _transition(state, opt)
                if step is None:
                    continue
                next_state, occ = step
                edges[p_idx].append((state, next_state, occ))
                forward_states[p_idx + 1].add(next_state)

    valid_states: list[set[tuple[str, str | None]]] = [set() for _ in range(n_periods + 1)]
    valid_states[n_periods] = set(forward_states[n_periods])
    for p_idx in range(n_periods - 1, first_p_idx - 1, -1):
        for state, next_state, _occ in edges[p_idx]:
            if next_state in valid_states[p_idx + 1]:
                valid_states[p_idx].add(state)

    if initial_state not in valid_states[first_p_idx]:
        return set()

    forced: set[tuple[str, str]] = set()
    for p_idx in range(first_p_idx, n_periods):
        pk = global_periods[p_idx]
        step_occs = [
            occ
            for state, next_state, occ in edges[p_idx]
            if state in valid_states[p_idx] and next_state in valid_states[p_idx + 1]
        ]
        if not step_occs:
            continue
        common = set(step_occs[0])
        for occ in step_occs[1:]:
            common &= occ
        for site_id in common:
            forced.add((pk, site_id))
    return forced


def _required_action_policy_floors(
    options_by_entity: dict[str, tuple[ActionOption, ...]],
    constraints: NetPlanConstraints,
    *,
    full_options_by_entity: dict[str, tuple[ActionOption, ...]] | None = None,
) -> _RequiredActionPolicyFloors:
    if any(not options for options in options_by_entity.values()):
        return _RequiredActionPolicyFloors()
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
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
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
            return _RequiredActionPolicyFloors()

    for action, maximum in constraints.max_action_counts.items():
        forced = (
            int(
                _sum_trajectory_bound(
                    options_by_entity,
                    full_map,
                    metric=lambda opt, target=action: 1.0 if opt.action is target else 0.0,
                    take_max=False,
                    constraints=constraints,
                    is_multiperiod=is_multiperiod,
                )
            )
            if is_multiperiod
            else sum(
                1
                for options in options_by_entity.values()
                if options and all(o.action is action for o in options)
            )
        )
        if forced > maximum:
            return _RequiredActionPolicyFloors()

    entities = sorted(options_by_entity)
    trajectories_by_entity: list[list[tuple[ActionOption, ...]]] = []
    for entity in entities:
        trajs = _entity_trajectories(
            options_by_entity[entity],
            full_options=full_map[entity],
            max_trajectories=MAX_INDEPENDENT_DECISION_COMBINATIONS,
            constraints=constraints,
            is_multiperiod=is_multiperiod,
        )
        if not trajs:
            return _RequiredActionPolicyFloors()
        trajectories_by_entity.append(trajs)

    combinations = 1
    exceeds_search_limit = False
    for trajs in trajectories_by_entity:
        combinations *= len(trajs)
        if combinations > MAX_INDEPENDENT_DECISION_COMBINATIONS:
            exceeds_search_limit = True
            break

    global_res_caps = (
        ("construction_days", constraints.max_construction_days),
        ("equipment_units", constraints.max_equipment_units),
        ("labour_headcount", constraints.max_labour_headcount),
    )
    period_res_caps = (
        ("construction_days", constraints.max_construction_days_by_period),
        ("equipment_units", constraints.max_equipment_units_by_period),
        ("labour_headcount", constraints.max_labour_headcount_by_period),
    )
    period_excess_specs = (
        (
            "max_budget_by_period",
            None,
            constraints.max_budget_by_period,
            lambda opt: _effective_budget_cost(opt, constraints),
        ),
        (
            "max_construction_days_by_period",
            "construction_days",
            constraints.max_construction_days_by_period,
            lambda opt: float(opt.construction_days),
        ),
        (
            "max_equipment_units_by_period",
            "equipment_units",
            constraints.max_equipment_units_by_period,
            lambda opt: float(opt.equipment_units),
        ),
        (
            "max_labour_headcount_by_period",
            "labour_headcount",
            constraints.max_labour_headcount_by_period,
            lambda opt: float(opt.labour_headcount),
        ),
    )
    active_resource_caps: list[
        tuple[str, str | None, str | None, Decimal, Callable[[ActionOption], float]]
    ] = [
        (
            "max_budget",
            None,
            None,
            _decimal_value(constraints.max_budget),
            lambda opt: _effective_budget_cost(opt, constraints),
        ),
    ]
    for attr, cap in global_res_caps:
        if cap is not None:
            active_resource_caps.append(
                (
                    f"max_{attr}",
                    attr,
                    None,
                    _decimal_value(cap),
                    lambda opt, attr=attr: float(getattr(opt, attr)),
                )
            )
    for cap_label, attr_name, cap_map, metric in period_excess_specs:
        for pk, period_cap in sorted(cap_map.items()):
            active_resource_caps.append(
                (
                    f"{cap_label}.{pk}",
                    attr_name,
                    pk,
                    _decimal_value(period_cap),
                    metric,
                )
            )

    def _resource_usage(
        options_seq: Sequence[ActionOption],
        attr_name: str | None,
        period_key: str | None,
        metric: Callable[[ActionOption], float],
    ) -> Decimal | None:
        scoped = (
            options_seq
            if period_key is None
            else [
                opt
                for opt in options_seq
                if _normalized_period_key(opt.period_key) == period_key
            ]
        )
        if attr_name is not None and any(getattr(opt, attr_name) is None for opt in scoped):
            return None
        return _decimal_sum([metric(opt) for opt in scoped])

    def _minimal_conflict_union(conflict_sets: set[frozenset[str]]) -> tuple[str, ...]:
        minimal_conflict_sets = [
            conflict_set
            for conflict_set in conflict_sets
            if not any(other < conflict_set for other in conflict_sets)
        ]
        return tuple(
            sorted(cap for conflict_set in minimal_conflict_sets for cap in conflict_set)
        )

    if exceeds_search_limit:
        limit_msg = (
            "independent NetPlan search exceeds "
            f"{MAX_INDEPENDENT_DECISION_COMBINATIONS} decision combinations; "
            "reduce scenario size for exhaustive verification"
        )
        proven_joint_conflicts: set[str] = set()
        has_missing_resource = False
        cap_entity_usages: list[list[list[Decimal]]] = []
        cap_entity_mins: list[list[Decimal]] = []
        cap_total_mins: list[Decimal] = []
        individually_exceeded_caps: set[str] = set()
        for cap_label, attr_name, period_key, cap_dec, metric in active_resource_caps:
            entity_usages: list[list[Decimal]] = []
            entity_mins: list[Decimal] = []
            for trajs in trajectories_by_entity:
                usages: list[Decimal] = []
                for traj in trajs:
                    usage = _resource_usage(traj, attr_name, period_key, metric)
                    if usage is None:
                        has_missing_resource = True
                        break
                    usages.append(usage)
                if has_missing_resource:
                    break
                entity_usages.append(usages)
                entity_mins.append(min(usages))
            if has_missing_resource:
                break
            total_min = sum(entity_mins, Decimal("0"))
            cap_entity_usages.append(entity_usages)
            cap_entity_mins.append(entity_mins)
            cap_total_mins.append(total_min)
            if total_min > cap_dec:
                individually_exceeded_caps.add(cap_label)

        if not has_missing_resource:
            for e_idx, trajs in enumerate(trajectories_by_entity):
                entity_conflict_sets: set[frozenset[str]] = set()
                has_feasible_traj = False
                for t_idx in range(len(trajs)):
                    traj_conflicts: set[str] = set()
                    for c_idx, (cap_label, _attr_name, _period_key, cap_dec, _metric) in enumerate(
                        active_resource_caps
                    ):
                        lower_bound = cap_entity_usages[c_idx][e_idx][t_idx] + (
                            cap_total_mins[c_idx] - cap_entity_mins[c_idx][e_idx]
                        )
                        if lower_bound > cap_dec:
                            traj_conflicts.add(cap_label)
                    if not traj_conflicts:
                        has_feasible_traj = True
                        break
                    entity_conflict_sets.add(frozenset(traj_conflicts))
                if not has_feasible_traj and entity_conflict_sets:
                    entity_minimal_caps = _minimal_conflict_union(entity_conflict_sets)
                    if not set(entity_minimal_caps).issubset(individually_exceeded_caps):
                        proven_joint_conflicts.update(entity_minimal_caps)

        if proven_joint_conflicts:
            has_action_policy = bool(
                constraints.min_action_counts or constraints.max_action_counts
            )
            return _RequiredActionPolicyFloors(
                joint_resource_conflicts=tuple(sorted(proven_joint_conflicts)),
                joint_conflicts_independent_of_action_policy=True,
                search_limit_reason=limit_msg if has_action_policy else None,
            )
        raise _IndependentSearchLimit(limit_msg)

    best_effective: Decimal | None = None
    best_base: Decimal | None = None
    min_period_budget: dict[str, Decimal] = {}
    min_resource: dict[str, Decimal] = {}
    min_period_resource: dict[tuple[str, str], Decimal] = {}
    observed_conflict_sets: set[frozenset[str]] = set()
    found_resource_feasible = False
    found_ignoring_conflicts = False
    conflict_entities: set[str] = set()
    lease_reuse_entities: set[str] = set()
    lease_reuse_sites: set[str] = set()
    lease_reuse_periods: set[str] = set()
    for chosen_trajs in product(*trajectories_by_entity):
        selected = tuple(option for traj in chosen_trajs for option in traj)
        counts = Counter(option.action for option in selected)
        if not all(
            counts.get(action, 0) >= minimum
            for action, minimum in constraints.min_action_counts.items()
        ):
            continue
        if not all(
            counts.get(action, 0) <= maximum
            for action, maximum in constraints.max_action_counts.items()
        ):
            continue
        found_ignoring_conflicts = True
        dest_conflict = _has_destination_site_conflict(selected)
        occ_conflicts = _physical_site_occupancy_conflicts(selected, full_map)
        lease_reuse_conflicts = _terminated_store_lease_reuse_conflicts(
            selected, full_map, constraints=constraints
        )
        if dest_conflict or occ_conflicts or lease_reuse_conflicts:
            if dest_conflict:
                by_dest: defaultdict[str, set[str]] = defaultdict(set)
                for opt in selected:
                    site = _occupied_destination_site_id(opt)
                    if site is not None:
                        by_dest[site].add(opt.entity_id)
                for colliding in by_dest.values():
                    if len(colliding) > 1:
                        conflict_entities.update(colliding)
            for colliding in occ_conflicts.values():
                conflict_entities.update(colliding)
            for (pk, site), colliding in lease_reuse_conflicts.items():
                lease_reuse_periods.add(pk)
                lease_reuse_sites.add(site)
                lease_reuse_entities.update(colliding)
            continue
        effective = _decimal_sum([_effective_budget_cost(option, constraints) for option in selected])
        base = _decimal_sum([_base_budget_cost(option, constraints) for option in selected])
        best_effective = effective if best_effective is None else min(best_effective, effective)
        best_base = base if best_base is None else min(best_base, base)
        for pk in constraints.max_budget_by_period:
            pk_budget = _decimal_sum(
                [
                    _effective_budget_cost(option, constraints)
                    for option in selected
                    if _normalized_period_key(option.period_key) == pk
                ]
            )
            min_period_budget[pk] = (
                pk_budget if pk not in min_period_budget else min(min_period_budget[pk], pk_budget)
            )
        for attr, cap in global_res_caps:
            if cap is None or any(getattr(opt, attr) is None for opt in selected):
                continue
            res_val = _decimal_sum([float(getattr(opt, attr)) for opt in selected])
            min_resource[attr] = (
                res_val if attr not in min_resource else min(min_resource[attr], res_val)
            )
        for attr, pcaps in period_res_caps:
            for pk in pcaps:
                pk_opts = [
                    opt for opt in selected if _normalized_period_key(opt.period_key) == pk
                ]
                if any(getattr(opt, attr) is None for opt in pk_opts):
                    continue
                pk_val = _decimal_sum([float(getattr(opt, attr)) for opt in pk_opts])
                key = (attr, pk)
                min_period_resource[key] = (
                    pk_val
                    if key not in min_period_resource
                    else min(min_period_resource[key], pk_val)
                )
        # Evaluate every declared resource on THIS same complete portfolio.
        # Independent minima can come from incompatible choices (e.g. Q4
        # IMPROVE clears budget, Q1 IMPROVE clears labour). They prove no
        # joint feasibility and cannot diagnose such a conflict.
        portfolio_conflicts: set[str] = set()
        missing_resource = False
        for cap_label, attr_name, period_key, cap_dec, metric in active_resource_caps:
            usage = _resource_usage(selected, attr_name, period_key, metric)
            if usage is None:
                missing_resource = True
            elif usage > cap_dec:
                portfolio_conflicts.add(cap_label)
        # Missing inputs are not evidence of resource infeasibility. The input
        # boundary rejects them; do not manufacture a diagnosis here.
        if missing_resource:
            found_resource_feasible = True
        elif not portfolio_conflicts:
            # A conflict-free, policy-satisfying complete portfolio proves all
            # global/period budget and resource floors are simultaneously feasible.
            return _RequiredActionPolicyFloors()
        else:
            observed_conflict_sets.add(frozenset(portfolio_conflicts))
    if found_resource_feasible or not observed_conflict_sets:
        joint_conflicts: tuple[str, ...] = ()
    else:
        joint_conflicts = _minimal_conflict_union(observed_conflict_sets)
    return _RequiredActionPolicyFloors(
        min_effective_budget=best_effective,
        min_base_budget=best_base,
        min_period_budget=min_period_budget,
        min_resource=min_resource,
        min_period_resource=min_period_resource,
        joint_resource_conflicts=joint_conflicts,
        site_conflict_only=(
            found_ignoring_conflicts and best_effective is None and bool(conflict_entities)
        ),
        site_conflict_entities=tuple(sorted(conflict_entities)),
        lease_reuse_conflict_only=(
            found_ignoring_conflicts and best_effective is None and bool(lease_reuse_entities)
        ),
        lease_reuse_conflict_entities=tuple(sorted(lease_reuse_entities)),
        lease_reuse_conflict_sites=tuple(sorted(lease_reuse_sites)),
        lease_reuse_conflict_periods=tuple(sorted(lease_reuse_periods, key=_period_sort_key)),
    )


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
