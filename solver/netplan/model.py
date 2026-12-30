"""Pure NetPlan optimization model primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

NETPLAN_POLICY_VERSION = "netplan-network-policy-v1"
BUSINESS_UAT_UNVERIFIED = "BUSINESS_UAT_UNVERIFIED"
BUSINESS_UAT_VERIFIED = "BUSINESS_UAT_VERIFIED"
GOVERNED_DISABLED = "GOVERNED_DISABLED"
GOVERNED_ENABLED = "GOVERNED_ENABLED"
RESERVED_PERIOD_KEY_DELIMITER = "@"


class OptionDomainContractError(ValueError):
    """An option domain the current identity or period rules do not accept.

    Raised only for rules added after scenarios had already been persisted, so
    a stored domain can break one without being corrupt. New input is refused
    like any other ``ValueError``; ``ScenarioSolveRecord.is_stale`` tells it
    apart from an inconsistent domain, which no release accepted.
    """


def _validate_period_key_delimiter(
    period_key: str,
    *,
    field_name: str = "period_key",
) -> str:
    """Reject the multi-period slot delimiter ``@`` inside period keys."""
    if RESERVED_PERIOD_KEY_DELIMITER in period_key:
        raise OptionDomainContractError(
            f"{field_name} cannot contain reserved delimiter "
            f"{RESERVED_PERIOD_KEY_DELIMITER!r}: {period_key!r}"
        )
    return period_key


class NetworkAction(StrEnum):
    OPEN = "OPEN"
    KEEP = "KEEP"
    IMPROVE = "IMPROVE"
    MOVE = "MOVE"
    EXIT = "EXIT"


class LeaseAdmissibilityStatus(StrEnum):
    FEASIBLE = "FEASIBLE"
    INFEASIBLE_WINDOW = "INFEASIBLE_WINDOW"
    INFEASIBLE_LANDLORD = "INFEASIBLE_LANDLORD"
    PENALTY_REQUIRED = "PENALTY_REQUIRED"
    UNMEASURED = "UNMEASURED"


class LandlordConsentStatus(StrEnum):
    APPROVED = "APPROVED"
    PENDING = "PENDING"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


def _parse_finite_float(
    value: Any,
    *,
    field_name: str,
    non_negative: bool = False,
) -> float:
    """Parse a finite float without raising OverflowError or coercing booleans."""
    if isinstance(value, bool):
        raise ValueError(
            f"{field_name} must be a finite number"
            f"{' >= 0.0' if non_negative else ''}, got {type(value).__name__}"
        )
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"{field_name} must be a finite number"
            f"{' >= 0.0' if non_negative else ''}, got {value!r}"
        ) from exc
    if not math.isfinite(numeric) or (non_negative and numeric < 0.0):
        raise ValueError(
            f"{field_name} must be a finite number"
            f"{' >= 0.0' if non_negative else ''}, got {value!r}"
        )
    return numeric


def _require_bool(value: Any, *, field_name: str) -> bool:
    """Require an explicit JSON/Python boolean; never coerce non-empty strings like 'false' to True."""
    if isinstance(value, bool):
        return value
    raise ValueError(
        f"{field_name} must be a boolean, got {value!r} ({type(value).__name__})"
    )


@dataclass(frozen=True)
class LeaseAdmissibilityResult:
    """Outcome of evaluating lease feasibility for one network planning option."""

    entity_id: str
    action: NetworkAction
    status: LeaseAdmissibilityStatus
    fail_closed_triggered: bool
    adjusted_budget_cost: float | None
    overlap_window_days: int | None
    reason: str
    evidence_snapshot_id: str
    is_simulated: bool = False
    lease_cost_delta: float | None = None
    # Option budget cost before this lease evaluation was applied. Recorded by
    # the option builder so disabling/re-evaluating lease admissibility restores
    # the exact pre-lease cost; EXIT replaces the option cost with the measured
    # lease exit cost, so the original cannot be recovered from the delta.
    base_budget_cost: float | None = None
    # Option source snapshot lineage before this lease evaluation was applied.
    # The lease snapshot may legitimately share an id with a snapshot the
    # option already carried (one export can supply store and lease data), so
    # stripping by name would delete original lineage; restore this instead.
    base_source_snapshot_ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        _require_bool(self.fail_closed_triggered, field_name="fail_closed_triggered")
        if self.base_source_snapshot_ids is not None:
            object.__setattr__(
                self,
                "base_source_snapshot_ids",
                tuple(str(item) for item in self.base_source_snapshot_ids),
            )
        if self.base_budget_cost is not None and self.base_budget_cost < 0.0:
            raise ValueError(
                f"base_budget_cost must be >= 0.0, got {self.base_budget_cost}"
            )
        _require_bool(self.is_simulated, field_name="is_simulated")
        if self.adjusted_budget_cost is not None and self.adjusted_budget_cost < 0.0:
            raise ValueError(
                f"adjusted_budget_cost must be >= 0.0, got {self.adjusted_budget_cost}"
            )
        if self.lease_cost_delta is not None and self.lease_cost_delta < 0.0:
            raise ValueError(
                f"lease_cost_delta must be >= 0.0, got {self.lease_cost_delta}"
            )
        if self.overlap_window_days is not None and self.overlap_window_days < 0:
            raise ValueError(
                f"overlap_window_days must be >= 0, got {self.overlap_window_days}"
            )

    @property
    def is_admissible(self) -> bool:
        return (
            not self.fail_closed_triggered
            and self.status
            in {
                LeaseAdmissibilityStatus.FEASIBLE,
                LeaseAdmissibilityStatus.PENALTY_REQUIRED,
            }
            and self.adjusted_budget_cost is not None
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> LeaseAdmissibilityResult:
        adjusted = _optional_float(
            data.get("adjusted_budget_cost"),
            field_name="adjusted_budget_cost",
            non_negative=True,
        )
        delta = _optional_float(
            data.get("lease_cost_delta"),
            field_name="lease_cost_delta",
            non_negative=True,
        )
        base = _optional_float(
            data.get("base_budget_cost"),
            field_name="base_budget_cost",
            non_negative=True,
        )
        overlap_raw = data.get("overlap_window_days")
        overlap = None if overlap_raw is None else int(overlap_raw)
        if overlap is not None and overlap < 0:
            raise ValueError(f"overlap_window_days must be >= 0, got {overlap}")
        base_snaps_raw = data.get("base_source_snapshot_ids")
        if base_snaps_raw is not None and (
            isinstance(base_snaps_raw, (str, bytes))
            or not isinstance(base_snaps_raw, (list, tuple))
        ):
            raise ValueError(
                "base_source_snapshot_ids must be a list of snapshot ids, "
                f"got {base_snaps_raw!r}"
            )
        return cls(
            entity_id=str(data["entity_id"]),
            action=NetworkAction(str(data["action"]).upper()),
            status=LeaseAdmissibilityStatus(str(data["status"]).upper()),
            fail_closed_triggered=_require_bool(
                data["fail_closed_triggered"], field_name="fail_closed_triggered"
            ),
            adjusted_budget_cost=adjusted,
            overlap_window_days=overlap,
            reason=str(data["reason"]),
            evidence_snapshot_id=str(data["evidence_snapshot_id"]),
            is_simulated=_require_bool(
                data.get("is_simulated", False), field_name="is_simulated"
            ),
            lease_cost_delta=delta,
            base_budget_cost=base,
            base_source_snapshot_ids=(
                None
                if base_snaps_raw is None
                else tuple(str(item) for item in base_snaps_raw)
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "entity_id": self.entity_id,
            "action": self.action.value,
            "status": self.status.value,
            "fail_closed_triggered": self.fail_closed_triggered,
            "adjusted_budget_cost": self.adjusted_budget_cost,
            "overlap_window_days": self.overlap_window_days,
            "reason": self.reason,
            "evidence_snapshot_id": self.evidence_snapshot_id,
            "is_simulated": self.is_simulated,
        }
        if self.lease_cost_delta is not None:
            payload["lease_cost_delta"] = self.lease_cost_delta
        if self.base_budget_cost is not None:
            payload["base_budget_cost"] = self.base_budget_cost
        if self.base_source_snapshot_ids is not None:
            payload["base_source_snapshot_ids"] = list(self.base_source_snapshot_ids)
        return payload


class ConstraintClass(StrEnum):
    """The hard-constraint classes a network plan must honour (ODP-FR-NET-002).

    The solver does not model all of them. That is not by itself a defect --
    a plan built without a construction-capacity figure cannot honour one --
    but reporting such a plan as simply "feasible" is, because "feasible under
    the constraints we modelled" and "feasible under all eight" are different
    claims that read identically.

    ``NetPlanConstraints.modelled_classes`` and the matching field on the solve
    result keep those two apart, so a reader can tell which question the answer
    is an answer to.
    """

    CAPITAL = "CAPITAL"
    LEASE = "LEASE"
    CONSTRUCTION = "CONSTRUCTION"
    EQUIPMENT = "EQUIPMENT"
    LABOUR = "LABOUR"
    COVERAGE = "COVERAGE"
    DILUTION = "DILUTION"
    SEQUENCING = "SEQUENCING"


@dataclass(frozen=True)
class ActionOption:
    entity_id: str
    action: NetworkAction
    expected_gross_margin: float
    budget_cost: float
    risk_score: float
    capacity_delta: int = 0

    # Per-option consumption of the shared delivery resources. ``None`` means
    # the caller did not supply the figure -- distinct from 0.0, which is a
    # measured claim that this option consumes none of that resource. A cap set
    # against a resource no option declares is refused rather than silently
    # treated as unconstrained.
    construction_days: float | None = None
    equipment_units: float | None = None
    labour_headcount: float | None = None

    # Aggregate network effects.
    coverage_delta: float | None = None

    # Cannibalisation is an interaction between selected sites, not a per-option
    # cost, so it is expressed as the catchment an option lands in; the solver
    # caps how many openings may share one.
    dilution_zone_id: str = ""

    # Declared for sequencing. The model has no time dimension yet, so this is
    # carried and reported, never constrained -- see ConstraintClass.SEQUENCING.
    period_key: str = ""

    source_snapshot_ids: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    # Physical destination candidate site occupied by a MOVE action (or
    # optionally overridden for OPEN). Preserved across option serialization so
    # both MIP and CP-SAT solvers enforce single-occupancy mutual exclusion
    # across candidate OPEN and store MOVE actions targeting the same site.
    destination_site_id: str | None = None
    # Evaluated lease admissibility outcome (ODP-FR-NET-002 / D18).
    # ``None`` means lease admissibility was not evaluated for this option; when
    # ``NetPlanConstraints.enforce_lease_admissibility`` is enabled, both
    # solvers refuse options with ``None`` fail-closed rather than assuming
    # admissibility.
    lease_admissibility: LeaseAdmissibilityResult | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ActionOption:
        raw_dest = data.get("destination_site_id")
        destination_site_id = (
            str(raw_dest).strip()
            if raw_dest is not None and str(raw_dest).strip()
            else None
        )
        raw_lease = data.get("lease_admissibility")
        parsed_lease = (
            raw_lease
            if isinstance(raw_lease, LeaseAdmissibilityResult)
            else (
                LeaseAdmissibilityResult.from_mapping(raw_lease)
                if isinstance(raw_lease, Mapping)
                else None
            )
        )
        return cls(
            entity_id=str(data["entity_id"]),
            action=NetworkAction(str(data["action"]).upper()),
            expected_gross_margin=_parse_finite_float(
                data.get("expected_gross_margin", data.get("expected_gm", 0.0)),
                field_name="expected_gross_margin",
            ),
            budget_cost=_parse_finite_float(
                data.get("budget_cost", data.get("cost", 0.0)),
                field_name="budget_cost",
            ),
            risk_score=_bounded(data.get("risk_score", data.get("risk", 0.0))),
            capacity_delta=int(data.get("capacity_delta", 0)),
            construction_days=_optional_float(
                data.get("construction_days"), field_name="construction_days"
            ),
            equipment_units=_optional_float(
                data.get("equipment_units"), field_name="equipment_units"
            ),
            labour_headcount=_optional_float(
                data.get("labour_headcount"), field_name="labour_headcount"
            ),
            coverage_delta=_optional_float(
                data.get("coverage_delta"), field_name="coverage_delta"
            ),
            dilution_zone_id=str(data.get("dilution_zone_id", "")),
            period_key=str(data.get("period_key", "")),
            source_snapshot_ids=tuple(str(v) for v in data.get("source_snapshot_ids", ())),
            notes=tuple(str(v) for v in data.get("notes", ())),
            destination_site_id=destination_site_id,
            lease_admissibility=parsed_lease,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "entity_id": self.entity_id,
            "action": self.action.value,
            "expected_gross_margin": self.expected_gross_margin,
            "budget_cost": self.budget_cost,
            "risk_score": self.risk_score,
            "capacity_delta": self.capacity_delta,
            "construction_days": self.construction_days,
            "equipment_units": self.equipment_units,
            "labour_headcount": self.labour_headcount,
            "coverage_delta": self.coverage_delta,
            "dilution_zone_id": self.dilution_zone_id,
            "period_key": self.period_key,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "notes": list(self.notes),
        }
        if self.destination_site_id is not None:
            payload["destination_site_id"] = self.destination_site_id
        if self.lease_admissibility is not None:
            payload["lease_admissibility"] = self.lease_admissibility.to_dict()
        return payload


_PERIOD_CAP_FIELDS = (
    "max_budget_by_period",
    "max_construction_days_by_period",
    "max_equipment_units_by_period",
    "max_labour_headcount_by_period",
)


@dataclass(frozen=True)
class NetPlanConstraints:
    max_budget: float
    min_expected_gross_margin: float | None = None
    min_capacity_delta: int | None = None
    max_average_risk: float | None = None
    min_action_counts: Mapping[NetworkAction, int] = field(default_factory=dict)
    max_action_counts: Mapping[NetworkAction, int] = field(default_factory=dict)

    # Shared delivery resources. Each is the same shape as the budget: every
    # option consumes some, and the plan may not consume more than exists.
    max_construction_days: float | None = None
    max_equipment_units: float | None = None
    max_labour_headcount: float | None = None

    # The network may not be left thinner than this by the plan as a whole.
    min_coverage_delta: float | None = None

    # At most this many OPEN actions may land in one catchment. A linear stand-in
    # for cannibalisation: the full effect is pairwise between sites, which this
    # model cannot express, but "do not open three stores in one catchment" is
    # the part of it that a count can carry honestly.
    max_open_per_dilution_zone: int | None = None

    # Lease admissibility hard constraint (ODP-FR-NET-002 / D18). When enabled
    # (or when ``max_lease_overlap_days`` is supplied), every option must carry
    # a ``LeaseAdmissibilityResult``; options marked UNMEASURED, INFEASIBLE_WINDOW,
    # or INFEASIBLE_LANDLORD (or exceeding ``max_lease_overlap_days``) are
    # excluded by hard constraints in both MIP and CP-SAT solvers.
    enforce_lease_admissibility: bool = False
    max_lease_overlap_days: int | None = None

    # Multi-period sequencing & per-period resource caps (ODP-FR-NET-002).
    # Empty/False defaults preserve the exact single-period contract and hash.
    enforce_multiperiod_sequencing: bool = False
    max_budget_by_period: Mapping[str, float] = field(default_factory=dict)
    max_construction_days_by_period: Mapping[str, float] = field(default_factory=dict)
    max_equipment_units_by_period: Mapping[str, float] = field(default_factory=dict)
    max_labour_headcount_by_period: Mapping[str, float] = field(default_factory=dict)

    policy_version: str = NETPLAN_POLICY_VERSION

    def __post_init__(self) -> None:
        _require_bool(
            self.enforce_multiperiod_sequencing,
            field_name="enforce_multiperiod_sequencing",
        )
        for field_name in _PERIOD_CAP_FIELDS:
            normalized = _period_cap_mapping(
                getattr(self, field_name), field_name=field_name
            )
            object.__setattr__(self, field_name, normalized)

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Reload constraints persisted before the per-period caps existed.

        Durable scenarios are pickles, so an earlier one has none of these keys.
        The scalar fields added since fall back to their class defaults, but a
        ``default_factory`` leaves no class attribute to fall back to. An absent
        cap means none was declared -- the single-period contract -- so it
        reloads empty; a cap that was recorded is kept exactly as stored.
        """
        restored = dict(state)
        for field_name in _PERIOD_CAP_FIELDS:
            restored.setdefault(field_name, {})
        self.__dict__.update(restored)

    @property
    def lease_constraint_active(self) -> bool:
        return bool(self.enforce_lease_admissibility or self.max_lease_overlap_days is not None)

    @property
    def has_period_caps(self) -> bool:
        return bool(
            self.max_budget_by_period
            or self.max_construction_days_by_period
            or self.max_equipment_units_by_period
            or self.max_labour_headcount_by_period
        )

    def _declared_cap_period_identities(self) -> set[tuple[str, Any]]:
        from solver.netplan.lease import parse_planning_horizon

        identities: set[tuple[str, Any]] = set()
        for cap_map in (
            self.max_budget_by_period,
            self.max_construction_days_by_period,
            self.max_equipment_units_by_period,
            self.max_labour_headcount_by_period,
        ):
            for period_key in cap_map:
                try:
                    identities.add(("calendar", parse_planning_horizon(period_key)))
                except ValueError:
                    identities.add(("opaque", period_key))
        return identities

    @property
    def sequencing_constraint_active(self) -> bool:
        return bool(
            self.enforce_multiperiod_sequencing
            or len(self._declared_cap_period_identities()) >= 2
        )

    def modelled_classes(self) -> tuple[ConstraintClass, ...]:
        """Which of the eight classes this constraint set actually binds.

        Capital is always bound: ``max_budget`` is required. The rest appear
        only when a cap or enforcement flag was supplied for them.
        """
        present = [ConstraintClass.CAPITAL]
        if self.lease_constraint_active:
            present.append(ConstraintClass.LEASE)
        if self.max_construction_days is not None or bool(self.max_construction_days_by_period):
            present.append(ConstraintClass.CONSTRUCTION)
        if self.max_equipment_units is not None or bool(self.max_equipment_units_by_period):
            present.append(ConstraintClass.EQUIPMENT)
        if self.max_labour_headcount is not None or bool(self.max_labour_headcount_by_period):
            present.append(ConstraintClass.LABOUR)
        if self.min_coverage_delta is not None:
            present.append(ConstraintClass.COVERAGE)
        if self.max_open_per_dilution_zone is not None:
            present.append(ConstraintClass.DILUTION)
        if self.sequencing_constraint_active:
            present.append(ConstraintClass.SEQUENCING)
        return tuple(present)

    def unmodelled_classes(self) -> tuple[ConstraintClass, ...]:
        """The complement: classes this solve says nothing about."""
        modelled = set(self.modelled_classes())
        return tuple(c for c in ConstraintClass if c not in modelled)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> NetPlanConstraints:
        return cls(
            max_budget=_parse_finite_float(data["max_budget"], field_name="max_budget"),
            min_expected_gross_margin=_optional_float(
                data.get("min_expected_gross_margin", data.get("min_expected_gm")),
                field_name="min_expected_gross_margin",
            ),
            min_capacity_delta=_optional_int(data.get("min_capacity_delta")),
            max_average_risk=_optional_float(
                data.get("max_average_risk", data.get("max_risk")),
                field_name="max_average_risk",
            ),
            min_action_counts=_action_count_mapping(data.get("min_action_counts", {})),
            max_action_counts=_action_count_mapping(data.get("max_action_counts", {})),
            max_construction_days=_optional_float(
                data.get("max_construction_days"), field_name="max_construction_days"
            ),
            max_equipment_units=_optional_float(
                data.get("max_equipment_units"), field_name="max_equipment_units"
            ),
            max_labour_headcount=_optional_float(
                data.get("max_labour_headcount"), field_name="max_labour_headcount"
            ),
            min_coverage_delta=_optional_float(
                data.get("min_coverage_delta"), field_name="min_coverage_delta"
            ),
            max_open_per_dilution_zone=_optional_int(data.get("max_open_per_dilution_zone")),
            enforce_lease_admissibility=_require_bool(
                data.get("enforce_lease_admissibility", False),
                field_name="enforce_lease_admissibility",
            ),
            max_lease_overlap_days=_optional_int(data.get("max_lease_overlap_days")),
            enforce_multiperiod_sequencing=_require_bool(
                data.get("enforce_multiperiod_sequencing", False),
                field_name="enforce_multiperiod_sequencing",
            ),
            max_budget_by_period=_optional_period_cap_input(data, "max_budget_by_period"),
            max_construction_days_by_period=_optional_period_cap_input(
                data, "max_construction_days_by_period"
            ),
            max_equipment_units_by_period=_optional_period_cap_input(
                data, "max_equipment_units_by_period"
            ),
            max_labour_headcount_by_period=_optional_period_cap_input(
                data, "max_labour_headcount_by_period"
            ),
            policy_version=str(data.get("policy_version", NETPLAN_POLICY_VERSION)),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "max_budget": self.max_budget,
            "min_expected_gross_margin": self.min_expected_gross_margin,
            "min_capacity_delta": self.min_capacity_delta,
            "max_average_risk": self.max_average_risk,
            "min_action_counts": {k.value: v for k, v in self.min_action_counts.items()},
            "max_action_counts": {k.value: v for k, v in self.max_action_counts.items()},
            "max_construction_days": self.max_construction_days,
            "max_equipment_units": self.max_equipment_units,
            "max_labour_headcount": self.max_labour_headcount,
            "min_coverage_delta": self.min_coverage_delta,
            "max_open_per_dilution_zone": self.max_open_per_dilution_zone,
            "policy_version": self.policy_version,
            "modelled_constraint_classes": [c.value for c in self.modelled_classes()],
            "unmodelled_constraint_classes": [c.value for c in self.unmodelled_classes()],
        }
        if self.enforce_lease_admissibility or self.max_lease_overlap_days is not None:
            payload["enforce_lease_admissibility"] = self.enforce_lease_admissibility
            payload["max_lease_overlap_days"] = self.max_lease_overlap_days
        if self.enforce_multiperiod_sequencing:
            payload["enforce_multiperiod_sequencing"] = True
        if self.max_budget_by_period:
            payload["max_budget_by_period"] = dict(self.max_budget_by_period)
        if self.max_construction_days_by_period:
            payload["max_construction_days_by_period"] = dict(self.max_construction_days_by_period)
        if self.max_equipment_units_by_period:
            payload["max_equipment_units_by_period"] = dict(self.max_equipment_units_by_period)
        if self.max_labour_headcount_by_period:
            payload["max_labour_headcount_by_period"] = dict(self.max_labour_headcount_by_period)
        return payload


@dataclass(frozen=True)
class ManagementBaselineInput:
    baseline_id: str
    baseline_name: str
    scenario_id: str
    actions_by_entity: Mapping[str, NetworkAction]
    approval_receipt_id: str
    source_snapshot_ids: tuple[str, ...] = ()
    scope: str = ""
    release_id: str = ""

    def compute_canonical_hash(
        self,
        constraints: NetPlanConstraints | None = None,
        risk_penalty: float = 100_000.0,
    ) -> str:
        payload = {
            "baseline_id": self.baseline_id,
            "baseline_name": self.baseline_name,
            "scenario_id": self.scenario_id,
            "actions_by_entity": {k: v.value for k, v in sorted(self.actions_by_entity.items())},
            "source_snapshot_ids": sorted(self.source_snapshot_ids),
            "scope": self.scope,
            "release_id": self.release_id,
            "risk_penalty": float(risk_penalty),
        }
        if constraints is not None:
            payload["constraints"] = constraints.to_dict()
        return canonical_sha256(payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_id": self.baseline_id,
            "baseline_name": self.baseline_name,
            "scenario_id": self.scenario_id,
            "actions_by_entity": {k: v.value for k, v in self.actions_by_entity.items()},
            "approval_receipt_id": self.approval_receipt_id,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "scope": self.scope,
            "release_id": self.release_id,
            "business_uat_status": BUSINESS_UAT_UNVERIFIED,
            "governance_status": GOVERNED_DISABLED,
        }


@dataclass(frozen=True)
class ManagementApprovalReceipt:
    """Immutable readback from the configured management approval authority."""

    receipt_id: str
    source_system: str
    principal_id: str
    principal_role: str
    decision: str
    approval_reference_id: str
    issued_at: str
    expires_at: str
    scenario_id: str
    baseline_id: str
    baseline_name: str
    scope: str
    release_id: str
    policy_version: str
    actions_by_entity: Mapping[str, NetworkAction]
    source_snapshot_ids: tuple[str, ...]
    baseline_content_hash: str
    solver_problem_hash: str
    receipt_hash: str

    def compute_receipt_hash(self) -> str:
        return canonical_sha256(
            {
                "receipt_id": self.receipt_id,
                "source_system": self.source_system,
                "principal_id": self.principal_id,
                "principal_role": self.principal_role,
                "decision": self.decision,
                "approval_reference_id": self.approval_reference_id,
                "issued_at": self.issued_at,
                "expires_at": self.expires_at,
                "scenario_id": self.scenario_id,
                "baseline_id": self.baseline_id,
                "baseline_name": self.baseline_name,
                "scope": self.scope,
                "release_id": self.release_id,
                "policy_version": self.policy_version,
                "actions_by_entity": {
                    entity_id: action.value
                    for entity_id, action in sorted(self.actions_by_entity.items())
                },
                "source_snapshot_ids": sorted(self.source_snapshot_ids),
                "baseline_content_hash": self.baseline_content_hash,
                "solver_problem_hash": self.solver_problem_hash,
            }
        )


@dataclass(frozen=True)
class ManagementApprovalExpectation:
    receipt_id: str
    scenario_id: str
    baseline_id: str
    baseline_name: str
    scope: str
    release_id: str
    policy_version: str
    actions_by_entity: Mapping[str, NetworkAction]
    source_snapshot_ids: tuple[str, ...]
    baseline_content_hash: str
    solver_problem_hash: str


@dataclass(frozen=True)
class _AuthorityVerificationAttestation:
    """Opaque proof that the configured verifier performed authority readback."""

    attestation_id: str
    receipt_hash: str
    expectation_hash: str
    authority_identity_hash: str
    verified_at: str
    seal: str


_AUTHORITY_ATTESTATION_KEY = secrets.token_bytes(32)


@dataclass(frozen=True)
class ManagementApprovalVerification:
    verified: bool
    receipt: ManagementApprovalReceipt | None
    violations: tuple[str, ...]
    _authority_attestation: _AuthorityVerificationAttestation | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    @property
    def authority_attestation_id(self) -> str | None:
        attestation = self._authority_attestation
        return attestation.attestation_id if attestation is not None else None

    @property
    def authority_binding_hash(self) -> str | None:
        attestation = self._authority_attestation
        if attestation is None:
            return None
        return canonical_sha256(_attestation_public_payload(attestation))

    @property
    def authority_verified_at(self) -> str | None:
        attestation = self._authority_attestation
        return attestation.verified_at if attestation is not None else None

    def authority_attests_receipt(self, receipt: ManagementApprovalReceipt) -> bool:
        attestation = self._authority_attestation
        return (
            self.verified
            and self.receipt == receipt
            and not self.violations
            and attestation is not None
            and _authority_attestation_is_valid(attestation, receipt)
        )


class ManagementApprovalReceiptVerifier(Protocol):
    def verify(
        self,
        expectation: ManagementApprovalExpectation,
    ) -> ManagementApprovalVerification: ...


class FixedManagementApprovalReceiptVerifier:
    """Resolve only receipts read back from one configured authority and principal."""

    def __init__(
        self,
        *,
        receipts: Mapping[str, ManagementApprovalReceipt],
        source_system: str,
        principal_id: str,
        principal_role: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        fixed_identity = (source_system, principal_id, principal_role)
        if any(not value.strip() or value.strip().upper() == "ANY" for value in fixed_identity):
            raise ValueError(
                "approval source system, principal, and role must be fixed non-wildcard values"
            )
        self._receipts = dict(receipts)
        self._source_system = source_system
        self._principal_id = principal_id
        self._principal_role = principal_role
        self._clock = clock or (lambda: datetime.now(UTC))

    def verify(
        self,
        expectation: ManagementApprovalExpectation,
    ) -> ManagementApprovalVerification:
        violations: list[str] = []
        receipt_id = expectation.receipt_id.strip()
        if not receipt_id or receipt_id.upper() in {"ANY", "UNVERIFIED"}:
            return ManagementApprovalVerification(
                verified=False,
                receipt=None,
                violations=("approval_receipt_id_invalid",),
            )

        receipt = self._receipts.get(receipt_id)
        if receipt is None:
            return ManagementApprovalVerification(
                verified=False,
                receipt=None,
                violations=("authoritative_approval_unresolved",),
            )

        if receipt.receipt_id != receipt_id:
            violations.append("approval_receipt_id_mismatch")
        if receipt.source_system != self._source_system:
            violations.append("approval_source_system_mismatch")
        if receipt.principal_id != self._principal_id:
            violations.append("approval_principal_mismatch")
        if receipt.principal_role != self._principal_role:
            violations.append("approval_principal_role_mismatch")
        if receipt.decision != "APPROVED":
            violations.append("approval_decision_not_active")
        if not receipt.approval_reference_id.strip():
            violations.append("approval_reference_missing")

        issued_at = strict_utc_datetime(receipt.issued_at)
        expires_at = strict_utc_datetime(receipt.expires_at)
        authority_time = self._clock()
        evaluation_time = authority_time.astimezone(UTC) if authority_time.tzinfo else None
        if issued_at is None:
            violations.append("approval_issued_at_invalid")
        if expires_at is None:
            violations.append("approval_expires_at_invalid")
        if evaluation_time is None:
            violations.append("approval_evaluation_time_not_utc")
        elif issued_at is not None and issued_at > evaluation_time:
            violations.append("approval_issued_in_future")
        elif expires_at is not None and expires_at <= evaluation_time:
            violations.append("approval_expired")
        if issued_at is not None and expires_at is not None and expires_at <= issued_at:
            violations.append("approval_time_window_invalid")

        exact_matches = {
            "approval_scenario_mismatch": receipt.scenario_id == expectation.scenario_id,
            "approval_baseline_id_mismatch": receipt.baseline_id == expectation.baseline_id,
            "approval_baseline_name_mismatch": receipt.baseline_name == expectation.baseline_name,
            "approval_scope_mismatch": receipt.scope == expectation.scope,
            "approval_release_mismatch": receipt.release_id == expectation.release_id,
            "approval_policy_version_mismatch": (
                receipt.policy_version == expectation.policy_version
            ),
            "approval_actions_domain_mismatch": (
                dict(receipt.actions_by_entity) == dict(expectation.actions_by_entity)
            ),
            "approval_source_snapshots_mismatch": (
                tuple(sorted(receipt.source_snapshot_ids))
                == tuple(sorted(expectation.source_snapshot_ids))
            ),
            "approval_baseline_hash_mismatch": (
                receipt.baseline_content_hash == expectation.baseline_content_hash
            ),
            "approval_solver_problem_hash_mismatch": (
                receipt.solver_problem_hash == expectation.solver_problem_hash
            ),
            "approval_receipt_integrity_mismatch": (
                receipt.receipt_hash == receipt.compute_receipt_hash()
            ),
        }
        violations.extend(reason for reason, matches in exact_matches.items() if not matches)
        if violations:
            return ManagementApprovalVerification(
                verified=False,
                receipt=receipt,
                violations=tuple(violations),
            )
        # Attestation issuance deliberately lives only on this successful
        # fixed-authority readback path.  ManagementApprovalVerification is an
        # exported result type, so it must not expose a factory that lets a
        # caller turn its own receipt and identity assertions into authority.
        unsigned_attestation = _AuthorityVerificationAttestation(
            attestation_id=f"netplan-authority-attestation-{secrets.token_hex(16)}",
            receipt_hash=receipt.receipt_hash,
            expectation_hash=_expectation_hash(expectation),
            authority_identity_hash=_authority_identity_hash(
                source_system=self._source_system,
                principal_id=self._principal_id,
                principal_role=self._principal_role,
            ),
            verified_at=evaluation_time.isoformat().replace("+00:00", "Z"),
            seal="",
        )
        payload = canonical_sha256(
            _attestation_public_payload(unsigned_attestation)
        ).encode()
        attestation = _AuthorityVerificationAttestation(
            **{
                **_attestation_public_payload(unsigned_attestation),
                "seal": hmac.new(
                    _AUTHORITY_ATTESTATION_KEY,
                    payload,
                    hashlib.sha256,
                ).hexdigest(),
            }
        )
        verification = ManagementApprovalVerification(
            verified=True,
            receipt=receipt,
            violations=(),
        )
        object.__setattr__(verification, "_authority_attestation", attestation)
        return verification


@dataclass(frozen=True)
class ManagementBaselineComparisonReceipt:
    baseline_id: str
    baseline_feasible: bool
    baseline_objective_value: float | None
    solver_objective_value: float
    objective_gain_over_baseline: float | None
    superior_or_equal: bool
    baseline_canonical_hash: str = ""
    solver_problem_hash: str = ""
    solver_result_hash: str = ""
    scenario_hash: str = ""
    source_snapshot_hash: str = ""
    actions_domain_hash: str = ""
    approval_receipt_hash: str = ""
    comparison_output_hash: str = ""
    business_uat_status: str = BUSINESS_UAT_UNVERIFIED
    governance_status: str = GOVERNED_DISABLED
    approval_verified: bool = False
    baseline_constraint_violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_id": self.baseline_id,
            "baseline_feasible": self.baseline_feasible,
            "baseline_objective_value": self.baseline_objective_value,
            "solver_objective_value": self.solver_objective_value,
            "objective_gain_over_baseline": self.objective_gain_over_baseline,
            "superior_or_equal": self.superior_or_equal,
            "baseline_canonical_hash": self.baseline_canonical_hash,
            "solver_problem_hash": self.solver_problem_hash,
            "solver_result_hash": self.solver_result_hash,
            "scenario_hash": self.scenario_hash,
            "source_snapshot_hash": self.source_snapshot_hash,
            "actions_domain_hash": self.actions_domain_hash,
            "approval_receipt_hash": self.approval_receipt_hash,
            "comparison_output_hash": self.comparison_output_hash,
            "business_uat_status": self.business_uat_status,
            "governance_status": self.governance_status,
            "approval_verified": self.approval_verified,
            "baseline_constraint_violations": list(self.baseline_constraint_violations),
        }


@dataclass(frozen=True)
class InfeasibilityDiagnosis:
    violated_constraint: str
    affected_stores: tuple[str, ...]
    required_relaxation: str
    business_impact: str
    suggested_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "violated_constraint": self.violated_constraint,
            "affected_stores": list(self.affected_stores),
            "required_relaxation": self.required_relaxation,
            "business_impact": self.business_impact,
            "suggested_action": self.suggested_action,
        }


def _bounded(value: Any, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    numeric = _parse_finite_float(value, field_name="risk_score")
    return max(minimum, min(maximum, numeric))


def _optional_float(
    value: Any,
    *,
    field_name: str = "value",
    non_negative: bool = False,
) -> float | None:
    if value is None:
        return None
    return _parse_finite_float(value, field_name=field_name, non_negative=non_negative)


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _action_count_mapping(data: Mapping[str, Any]) -> dict[NetworkAction, int]:
    return {NetworkAction(str(action).upper()): int(count) for action, count in data.items()}


def _optional_period_cap_input(data: Mapping[str, Any], field_name: str) -> Any:
    raw = data.get(field_name)
    return {} if raw is None else raw


def _period_cap_mapping(data: Any, *, field_name: str) -> dict[str, float]:
    from solver.netplan.lease import parse_planning_horizon

    if not isinstance(data, Mapping):
        raise ValueError(f"{field_name} must be a mapping of period_key to non-negative float")
    normalized: dict[str, float] = {}
    interval_keys: dict[tuple[Any, Any], str] = {}
    opaque_keys: set[str] = set()
    for raw_key, raw_value in sorted(data.items(), key=lambda item: str(item[0])):
        if not isinstance(raw_key, str):
            raise ValueError(
                f"{field_name} keys must be non-empty period_key strings, got {type(raw_key).__name__}"
            )
        period_key = raw_key.strip()
        if not period_key:
            raise ValueError(f"{field_name} keys must be non-empty period_key strings")
        _validate_period_key_delimiter(period_key, field_name=f"{field_name} key")
        if period_key in normalized:
            raise ValueError(
                f"{field_name} contains conflicting period_key after normalization: {period_key!r}"
            )
        try:
            interval = parse_planning_horizon(period_key)
        except ValueError:
            opaque_keys.add(period_key)
        else:
            prior_key = interval_keys.setdefault(interval, period_key)
            if prior_key != period_key:
                raise ValueError(
                    f"{field_name} contains period_key aliases {prior_key!r} and {period_key!r} for the same interval"
                )
        if raw_value is None:
            raise ValueError(
                f"{field_name}[{period_key!r}] must be numeric, got {type(raw_value).__name__}"
            )
        normalized[period_key] = _parse_finite_float(
            raw_value,
            field_name=f"{field_name}[{period_key!r}]",
            non_negative=True,
        )
    if interval_keys and opaque_keys:
        raise ValueError(
            f"{field_name} mixes calendar and opaque period_key values; declare period_key consistently"
        )
    ordered_intervals = sorted(interval_keys.items(), key=lambda item: item[0])
    for ((prev_start, prev_end), prev_key), ((curr_start, curr_end), curr_key) in zip(
        ordered_intervals, ordered_intervals[1:], strict=False
    ):
        if curr_start <= prev_end:
            raise ValueError(
                f"{field_name} contains overlapping period_key intervals {prev_key!r} "
                f"({prev_start.isoformat()}..{prev_end.isoformat()}) and {curr_key!r} "
                f"({curr_start.isoformat()}..{curr_end.isoformat()})"
            )
    return normalized


def canonical_sha256(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _expectation_hash(expectation: ManagementApprovalExpectation) -> str:
    return canonical_sha256(
        {
            "receipt_id": expectation.receipt_id,
            "scenario_id": expectation.scenario_id,
            "baseline_id": expectation.baseline_id,
            "baseline_name": expectation.baseline_name,
            "scope": expectation.scope,
            "release_id": expectation.release_id,
            "policy_version": expectation.policy_version,
            "actions_by_entity": {
                entity_id: action.value
                for entity_id, action in sorted(expectation.actions_by_entity.items())
            },
            "source_snapshot_ids": sorted(expectation.source_snapshot_ids),
            "baseline_content_hash": expectation.baseline_content_hash,
            "solver_problem_hash": expectation.solver_problem_hash,
        }
    )


def _expectation_from_receipt(
    receipt: ManagementApprovalReceipt,
) -> ManagementApprovalExpectation:
    """Rebuild the complete expectation boundary from immutable readback."""

    return ManagementApprovalExpectation(
        receipt_id=receipt.receipt_id,
        scenario_id=receipt.scenario_id,
        baseline_id=receipt.baseline_id,
        baseline_name=receipt.baseline_name,
        scope=receipt.scope,
        release_id=receipt.release_id,
        policy_version=receipt.policy_version,
        actions_by_entity=receipt.actions_by_entity,
        source_snapshot_ids=receipt.source_snapshot_ids,
        baseline_content_hash=receipt.baseline_content_hash,
        solver_problem_hash=receipt.solver_problem_hash,
    )


def _authority_identity_hash(
    *,
    source_system: str,
    principal_id: str,
    principal_role: str,
) -> str:
    return canonical_sha256(
        {
            "source_system": source_system,
            "principal_id": principal_id,
            "principal_role": principal_role,
        }
    )


def _attestation_public_payload(
    attestation: _AuthorityVerificationAttestation,
) -> dict[str, str]:
    return {
        "attestation_id": attestation.attestation_id,
        "receipt_hash": attestation.receipt_hash,
        "expectation_hash": attestation.expectation_hash,
        "authority_identity_hash": attestation.authority_identity_hash,
        "verified_at": attestation.verified_at,
    }


def _authority_attestation_is_valid(
    attestation: _AuthorityVerificationAttestation,
    receipt: ManagementApprovalReceipt,
) -> bool:
    issued_at = strict_utc_datetime(receipt.issued_at)
    expires_at = strict_utc_datetime(receipt.expires_at)
    verified_at = strict_utc_datetime(attestation.verified_at)
    fixed_identity = (
        receipt.source_system,
        receipt.principal_id,
        receipt.principal_role,
    )
    if (
        not attestation.attestation_id
        or attestation.receipt_hash != receipt.receipt_hash
        or receipt.receipt_hash != receipt.compute_receipt_hash()
        or attestation.expectation_hash
        != _expectation_hash(_expectation_from_receipt(receipt))
        or attestation.authority_identity_hash
        != _authority_identity_hash(
            source_system=receipt.source_system,
            principal_id=receipt.principal_id,
            principal_role=receipt.principal_role,
        )
        or any(
            not value.strip() or value.strip().upper() == "ANY"
            for value in fixed_identity
        )
        or not receipt.receipt_id.strip()
        or receipt.receipt_id.strip().upper() in {"ANY", "UNVERIFIED"}
        or receipt.decision != "APPROVED"
        or not receipt.approval_reference_id.strip()
        or issued_at is None
        or expires_at is None
        or verified_at is None
        or issued_at > verified_at
        or expires_at <= verified_at
        or expires_at <= issued_at
    ):
        return False
    payload = canonical_sha256(_attestation_public_payload(attestation)).encode()
    expected_seal = hmac.new(
        _AUTHORITY_ATTESTATION_KEY,
        payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(attestation.seal, expected_seal)


def strict_utc_datetime(value: str) -> datetime | None:
    if not value or not value.endswith("Z"):
        return None
    try:
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError:
        return None
    return parsed if parsed.tzinfo is UTC or parsed.utcoffset() == UTC.utcoffset(parsed) else None


__all__ = [
    "BUSINESS_UAT_UNVERIFIED",
    "BUSINESS_UAT_VERIFIED",
    "GOVERNED_DISABLED",
    "GOVERNED_ENABLED",
    "NETPLAN_POLICY_VERSION",
    "ActionOption",
    "ConstraintClass",
    "FixedManagementApprovalReceiptVerifier",
    "InfeasibilityDiagnosis",
    "LandlordConsentStatus",
    "LeaseAdmissibilityResult",
    "LeaseAdmissibilityStatus",
    "ManagementApprovalExpectation",
    "ManagementApprovalReceipt",
    "ManagementApprovalReceiptVerifier",
    "ManagementApprovalVerification",
    "ManagementBaselineComparisonReceipt",
    "ManagementBaselineInput",
    "NetPlanConstraints",
    "NetworkAction",
    "canonical_sha256",
    "strict_utc_datetime",
]
