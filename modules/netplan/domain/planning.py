"""NetPlan domain model: scenario building, lifecycle, and outcome tracking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from solver.netplan import (
    BUSINESS_UAT_UNVERIFIED,
    BUSINESS_UAT_VERIFIED,
    DEFAULT_MAX_OVERLAP_DAYS,
    GOVERNED_DISABLED,
    GOVERNED_ENABLED,
    SOLVER_VERSION,
    ActionOption,
    CandidateSiteLeaseTerms,
    ConstraintClass,
    LeaseAdmissibilityChecker,
    LeaseAdmissibilityResult,
    LeaseAdmissibilityStatus,
    ManagementApprovalReceipt,
    ManagementApprovalVerification,
    NetPlanConstraints,
    NetworkAction,
    NetworkPlanSolveResult,
    StoreLeaseContract,
    canonical_sha256,
    compute_solver_problem_hash,
    parse_planning_horizon,
)
from solver.netplan.optimizer import (
    _is_candidate_defer_option,
    _normalized_period_key,
    _period_sort_key,
    _validate_option_domain,
)

NETPLAN_MODEL_VERSION = "netplan-network-baseline-v1"
NETPLAN_FEATURE_VERSION = "network-plan-view-v1"
NETPLAN_SOLVER_VERSION = SOLVER_VERSION


class NetPlanScenarioStatus(StrEnum):
    DRAFT = "draft"
    SOLVED = "solved"
    INFEASIBLE = "infeasible"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    OUTCOME_OBSERVED = "outcome_observed"
    CLOSED = "closed"


VALID_TRANSITIONS: dict[NetPlanScenarioStatus, frozenset[NetPlanScenarioStatus]] = {
    NetPlanScenarioStatus.DRAFT: frozenset(
        {NetPlanScenarioStatus.SOLVED, NetPlanScenarioStatus.INFEASIBLE}
    ),
    NetPlanScenarioStatus.SOLVED: frozenset(
        {NetPlanScenarioStatus.PENDING_APPROVAL, NetPlanScenarioStatus.REJECTED, NetPlanScenarioStatus.DRAFT}
    ),
    NetPlanScenarioStatus.INFEASIBLE: frozenset({NetPlanScenarioStatus.DRAFT}),
    NetPlanScenarioStatus.PENDING_APPROVAL: frozenset(
        {NetPlanScenarioStatus.APPROVED, NetPlanScenarioStatus.REJECTED}
    ),
    NetPlanScenarioStatus.APPROVED: frozenset({NetPlanScenarioStatus.EXECUTED}),
    NetPlanScenarioStatus.REJECTED: frozenset(),
    NetPlanScenarioStatus.EXECUTED: frozenset({NetPlanScenarioStatus.OUTCOME_OBSERVED}),
    NetPlanScenarioStatus.OUTCOME_OBSERVED: frozenset({NetPlanScenarioStatus.CLOSED}),
    NetPlanScenarioStatus.CLOSED: frozenset(),
}


class InvalidNetPlanTransitionError(ValueError):
    """Raised when a scenario moves through an invalid lifecycle edge."""


@dataclass(frozen=True)
class StatusTransition:
    from_status: NetPlanScenarioStatus
    to_status: NetPlanScenarioStatus
    actor: str
    reason: str
    occurred_at: datetime
    correlation_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "actor": self.actor,
            "reason": self.reason,
            "occurred_at": self.occurred_at.isoformat(),
            "correlation_id": self.correlation_id,
        }


def _decimal_add(left: float, right: float) -> float:
    return float(Decimal(str(float(left))) + Decimal(str(float(right))))


def _parse_optional_period_key(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"period_key must be a string, got {type(value).__name__}")
    cleaned = value.strip()
    if value != "" and not cleaned:
        raise ValueError("period_key cannot be whitespace-only")
    return cleaned


@dataclass(frozen=True)
class ExistingStoreInput:
    store_id: str
    baseline_gross_margin: float
    improve_gross_margin_uplift: float = 0.0
    improve_cost: float = 0.0
    move_gross_margin_uplift: float = 0.0
    move_cost: float = 0.0
    exit_cost: float = 0.0
    keep_risk: float = 0.1
    improve_risk: float = 0.25
    move_risk: float = 0.35
    exit_risk: float = 0.2
    current_capacity: int = 1
    source_snapshot_ids: tuple[str, ...] = ()
    move_destination_site_id: str | None = None
    period_key: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "period_key", _parse_optional_period_key(self.period_key))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ExistingStoreInput:
        raw_dest = data.get("move_destination_site_id")
        return cls(
            store_id=str(data["store_id"]),
            baseline_gross_margin=float(
                data.get("baseline_gross_margin", data.get("baseline_gm", 0.0))
            ),
            improve_gross_margin_uplift=float(
                data.get("improve_gross_margin_uplift", data.get("improve_gm_uplift", 0.0))
            ),
            improve_cost=float(data.get("improve_cost", 0.0)),
            move_gross_margin_uplift=float(
                data.get("move_gross_margin_uplift", data.get("move_gm_uplift", 0.0))
            ),
            move_cost=float(data.get("move_cost", 0.0)),
            exit_cost=float(data.get("exit_cost", 0.0)),
            keep_risk=_bounded(data.get("keep_risk", 0.1)),
            improve_risk=_bounded(data.get("improve_risk", 0.25)),
            move_risk=_bounded(data.get("move_risk", 0.35)),
            exit_risk=_bounded(data.get("exit_risk", 0.2)),
            current_capacity=int(data.get("current_capacity", 1)),
            source_snapshot_ids=tuple(str(v) for v in data.get("source_snapshot_ids", ())),
            move_destination_site_id=(
                str(raw_dest).strip() if raw_dest is not None and str(raw_dest).strip() else None
            ),
            period_key=_parse_optional_period_key(data.get("period_key", "")),
        )


@dataclass(frozen=True)
class CandidateSiteInput:
    candidate_site_id: str
    expected_gross_margin: float
    open_cost: float
    risk_score: float
    capacity_delta: int = 1
    source_snapshot_ids: tuple[str, ...] = ()
    period_key: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "period_key", _parse_optional_period_key(self.period_key))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CandidateSiteInput:
        return cls(
            candidate_site_id=str(data["candidate_site_id"]),
            expected_gross_margin=float(
                data.get("expected_gross_margin", data.get("expected_gm", 0.0))
            ),
            open_cost=float(data.get("open_cost", data.get("budget_cost", 0.0))),
            risk_score=_bounded(data.get("risk_score", data.get("risk", 0.3))),
            capacity_delta=int(data.get("capacity_delta", 1)),
            source_snapshot_ids=tuple(str(v) for v in data.get("source_snapshot_ids", ())),
            period_key=_parse_optional_period_key(data.get("period_key", "")),
        )


def _validate_evaluation_date(value: date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(
            "evaluation_date must be a datetime.date (not datetime), "
            f"got {value!r} ({type(value).__name__})"
        )
    return value


@dataclass(frozen=True)
class NetPlanScenario:
    scenario_id: str
    tenant_id: str
    scenario_name: str
    planning_horizon: str
    options_by_entity: dict[str, tuple[ActionOption, ...]]
    constraints: NetPlanConstraints
    status: NetPlanScenarioStatus
    created_at: datetime
    correlation_id: str
    model_version: str = NETPLAN_MODEL_VERSION
    feature_version: str = NETPLAN_FEATURE_VERSION
    solver_version: str = NETPLAN_SOLVER_VERSION
    status_history: tuple[StatusTransition, ...] = ()
    # The candidate whose actions are being advanced through approval. The
    # primary solve and its alternatives share one ScenarioSolveRecord, so the
    # selected candidate must be durable state rather than an Operator-only
    # display flag.
    selected_candidate_id: str | None = None
    # Explicit as-of evaluation date for lease admissibility. ``None`` means
    # derive the effective evaluation date from ``planning_horizon``'s start;
    # an explicit date is persisted across durable roundtrips and preserved on
    # subsequent partial-entity, constraint, lease, or horizon updates unless
    # explicitly replaced.
    evaluation_date: date | None = None

    def __post_init__(self) -> None:
        _validate_evaluation_date(self.evaluation_date)

    @classmethod
    def create(
        cls,
        *,
        tenant_id: str,
        scenario_name: str,
        planning_horizon: str,
        options_by_entity: dict[str, tuple[ActionOption, ...]],
        constraints: NetPlanConstraints,
        correlation_id: str,
        scenario_id: str | None = None,
        created_at: datetime | None = None,
        evaluation_date: date | None = None,
    ) -> NetPlanScenario:
        return cls(
            scenario_id=scenario_id or f"netplan-scenario-{uuid4()}",
            tenant_id=tenant_id,
            scenario_name=scenario_name,
            planning_horizon=planning_horizon,
            options_by_entity=options_by_entity,
            constraints=constraints,
            status=NetPlanScenarioStatus.DRAFT,
            created_at=created_at or datetime.now(UTC),
            correlation_id=correlation_id,
            evaluation_date=_validate_evaluation_date(evaluation_date),
        )

    def transition(
        self,
        to_status: NetPlanScenarioStatus,
        *,
        actor: str,
        reason: str,
        occurred_at: datetime | None = None,
        correlation_id: str | None = None,
    ) -> NetPlanScenario:
        if to_status not in VALID_TRANSITIONS.get(self.status, frozenset()):
            raise InvalidNetPlanTransitionError(
                f"cannot move scenario {self.scenario_id} from {self.status.value} to {to_status.value}"
            )
        transition = StatusTransition(
            from_status=self.status,
            to_status=to_status,
            actor=actor,
            reason=reason,
            occurred_at=occurred_at or datetime.now(UTC),
            correlation_id=correlation_id or self.correlation_id,
        )
        return replace(
            self,
            status=to_status,
            status_history=self.status_history + (transition,),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "tenant_id": self.tenant_id,
            "scenario_name": self.scenario_name,
            "planning_horizon": self.planning_horizon,
            "evaluation_date": (
                self.evaluation_date.isoformat()
                if self.evaluation_date is not None
                else None
            ),
            "status": self.status.value,
            "constraints": self.constraints.to_dict(),
            "options_by_entity": {
                entity: [option.to_dict() for option in options]
                for entity, options in self.options_by_entity.items()
            },
            "created_at": self.created_at.isoformat(),
            "correlation_id": self.correlation_id,
            "model_version": self.model_version,
            "feature_version": self.feature_version,
            "solver_version": self.solver_version,
            "selected_candidate_id": self.selected_candidate_id,
            "status_history": [transition.to_dict() for transition in self.status_history],
        }


@dataclass(frozen=True)
class ScenarioSolveRecord:
    scenario_id: str
    result: NetworkPlanSolveResult
    solved_at: datetime
    alternative_limit: int = 3
    execution_metadata: dict[str, Any] = field(default_factory=dict)
    problem_hash: str = ""
    model_version: str = NETPLAN_MODEL_VERSION

    def is_stale(self, scenario: NetPlanScenario, risk_penalty: float = 100_000.0) -> bool:
        if not self.problem_hash:
            return True
        if self.model_version != scenario.model_version:
            return True
        current_hash = compute_solver_problem_hash(
            scenario.options_by_entity,
            scenario.constraints,
            risk_penalty,
            self.alternative_limit,
            scenario.model_version,
        )
        return self.problem_hash != current_hash

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "result": self.result.to_dict(),
            "solved_at": self.solved_at.isoformat(),
            "alternative_limit": self.alternative_limit,
            "execution_metadata": self.execution_metadata,
            "problem_hash": self.problem_hash,
            "model_version": self.model_version,
        }


@dataclass(frozen=True)
class ConstraintDisclosureAcknowledgement:
    """A named person's signature against constraint classes this solve never tested.

    The solver reports `unmodelled_constraint_classes`; the disclosure policy
    decides which of those a human may accept rather than fix. This is the
    record of that acceptance, and it is designed so that it can only ever be
    read as an acceptance of *one* exposure, by *one* person, under *one*
    policy version, against *one* solve.

    Four bindings do that work, and each closes a specific way a signature
    could be stretched to cover something it was not given for:

    - `solver_problem_hash` -- the plan that was signed for. Change the
      scenario and the hash moves, so yesterday's signature does not carry to
      today's plan. This is the same hash `ScenarioSolveRecord.is_stale` uses,
      deliberately: staleness and acknowledgement reuse are the same question.
    - `policy_version_id` -- the rules that were in force. If the policy is
      superseded to make a class blocking, signatures taken under the older,
      more permissive version stop applying rather than grandfathering
      themselves in.
    - `acknowledged_classes` -- what was actually accepted. A signature for
      SEQUENCING is not a signature for LEASE.
    - `actor_id` with `actor_role` -- who accepted it, and under what
      authority. The role is copied from the verified management approval
      receipt, never from a caller-supplied string.

    Immutability is enforced in two places for two different threats. `frozen`
    stops accidental mutation in process; `receipt_hash` over the canonical
    content detects a rewritten record, whether it was rewritten by
    `dataclasses.replace` or by an UPDATE the database trigger somehow did not
    see. A receipt whose hash does not recompute is not a weakened receipt --
    `integrity_verified` is false and the approval path treats it as absent.
    """

    acknowledgement_id: str
    scenario_id: str
    tenant_id: str
    acknowledged_classes: tuple[ConstraintClass, ...]
    actor_id: str
    actor_role: str
    reason: str
    policy_version_id: str
    policy_label: str
    policy_version: str
    solver_problem_hash: str
    model_version: str
    approval_receipt_id: str
    acknowledged_at: datetime
    receipt_hash: str = ""
    # Alternatives share the solver problem hash. Bind the signature to the
    # exact candidate as well, otherwise a primary acknowledgement could be
    # replayed for a different Operator row.
    selected_candidate_id: str = ""
    selected_action_signature: tuple[tuple[str, str], ...] = ()
    selected_baseline_content_hash: str = ""

    def compute_receipt_hash(self) -> str:
        """Canonical digest of everything the acknowledgement asserts.

        `acknowledgement_id` is inside the digest: without it, two signatures
        with identical content would be interchangeable, and one could be
        presented in place of the other.
        """
        return canonical_sha256(
            {
                "acknowledgement_id": self.acknowledgement_id,
                "scenario_id": self.scenario_id,
                "tenant_id": self.tenant_id,
                "acknowledged_classes": sorted(
                    constraint_class.value
                    for constraint_class in self.acknowledged_classes
                ),
                "actor_id": self.actor_id,
                "actor_role": self.actor_role,
                "reason": self.reason,
                "policy_version_id": self.policy_version_id,
                "policy_label": self.policy_label,
                "policy_version": self.policy_version,
                "solver_problem_hash": self.solver_problem_hash,
                "model_version": self.model_version,
                "approval_receipt_id": self.approval_receipt_id,
                "acknowledged_at": self.acknowledged_at.isoformat(),
                "selected_candidate_id": self.selected_candidate_id,
                "selected_action_signature": [
                    list(item) for item in sorted(self.selected_action_signature)
                ],
                "selected_baseline_content_hash": self.selected_baseline_content_hash,
            }
        )

    def sealed(self) -> ConstraintDisclosureAcknowledgement:
        """Return this receipt with its content hash filled in."""
        return replace(self, receipt_hash=self.compute_receipt_hash())

    @property
    def integrity_verified(self) -> bool:
        """Whether the stored hash still matches the stored content."""
        return bool(self.receipt_hash) and self.receipt_hash == self.compute_receipt_hash()

    def covers(
        self,
        *,
        classes: Sequence[ConstraintClass],
        solver_problem_hash: str,
        policy_version_id: str,
        selected_action_signature: Sequence[tuple[str, str]] = (),
    ) -> bool:
        """Whether this signature answers for `classes` on this solve under this policy.

        Every check is an equality or a superset test, never a "close enough".
        The class test is a superset rather than an exact match so that a
        signature covering LEASE and SEQUENCING still answers a solve that only
        left SEQUENCING unmodelled -- signing for more exposure than the plan
        carries is not a reason to refuse it.
        """
        if not self.integrity_verified:
            return False
        if not self.reason.strip():
            return False
        if self.solver_problem_hash != solver_problem_hash or not solver_problem_hash:
            return False
        if self.policy_version_id != policy_version_id or not policy_version_id:
            return False
        if tuple(sorted(self.selected_action_signature)) != tuple(
            sorted(selected_action_signature)
        ):
            return False
        return set(classes).issubset(set(self.acknowledged_classes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "acknowledgement_id": self.acknowledgement_id,
            "scenario_id": self.scenario_id,
            "tenant_id": self.tenant_id,
            "acknowledged_classes": [
                constraint_class.value for constraint_class in self.acknowledged_classes
            ],
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "reason": self.reason,
            "policy_version_id": self.policy_version_id,
            "policy_label": self.policy_label,
            "policy_version": self.policy_version,
            "solver_problem_hash": self.solver_problem_hash,
            "model_version": self.model_version,
            "approval_receipt_id": self.approval_receipt_id,
            "acknowledged_at": self.acknowledged_at.isoformat(),
            "receipt_hash": self.receipt_hash,
            "integrity_verified": self.integrity_verified,
            "selected_candidate_id": self.selected_candidate_id,
            "selected_action_signature": [
                list(item) for item in sorted(self.selected_action_signature)
            ],
            "selected_baseline_content_hash": self.selected_baseline_content_hash,
        }


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    scenario_id: str
    actor_id: str
    decision: str
    reason: str
    decided_at: datetime
    policy_version: str
    authority_receipt: ManagementApprovalReceipt | None = None
    authority_verification: ManagementApprovalVerification | None = None
    verification_violations: tuple[str, ...] = ()

    # What the approved solve had, and had not, been tested against. Carried on
    # the approval rather than looked up from the solve later: the solve record
    # is mutable state that moves when the scenario is re-solved, and the
    # question this answers -- "what did the approver know?" -- has to stay
    # answerable afterwards.
    modelled_constraint_classes: tuple[ConstraintClass, ...] = ()
    unmodelled_constraint_classes: tuple[ConstraintClass, ...] = ()
    acknowledged_constraint_classes: tuple[ConstraintClass, ...] = ()
    disclosure_policy_version_id: str = ""
    disclosure_policy_label: str = ""
    disclosure_policy_version: str = ""
    disclosure_acknowledgement_id: str = ""
    solver_problem_hash: str = ""
    # The selected candidate is part of the durable approval subject. The
    # solve's problem hash alone is intentionally insufficient because all
    # alternatives come from the same optimization problem.
    selected_candidate_id: str = ""
    selected_action_signature: tuple[tuple[str, str], ...] = ()
    selected_baseline_content_hash: str = ""

    @property
    def is_approved(self) -> bool:
        return self.decision == "approved"

    @property
    def authentic_approval_verified(self) -> bool:
        return (
            self.is_approved
            and self.authority_receipt is not None
            and self.authority_verification is not None
            and not self.verification_violations
            and self.scenario_id == self.authority_receipt.scenario_id
            and self.actor_id == self.authority_receipt.principal_id
            and self.policy_version == self.authority_receipt.policy_version
            and (
                not self.selected_action_signature
                or tuple(
                    sorted(
                        (entity_id, action.value)
                        for entity_id, action in self.authority_receipt.actions_by_entity.items()
                    )
                )
                == tuple(sorted(self.selected_action_signature))
            )
            and (
                not self.selected_baseline_content_hash
                or self.selected_baseline_content_hash
                == self.authority_receipt.baseline_content_hash
            )
            and self.authority_verification.authority_attests_receipt(
                self.authority_receipt
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "scenario_id": self.scenario_id,
            "actor_id": self.actor_id,
            "decision": self.decision,
            "reason": self.reason,
            "decided_at": self.decided_at.isoformat(),
            "policy_version": self.policy_version,
            "approval_receipt_id": (
                self.authority_receipt.receipt_id if self.authority_receipt else None
            ),
            "approval_reference_id": (
                self.authority_receipt.approval_reference_id
                if self.authority_receipt
                else None
            ),
            "approval_source_system": (
                self.authority_receipt.source_system if self.authority_receipt else None
            ),
            "approval_principal_id": (
                self.authority_receipt.principal_id if self.authority_receipt else None
            ),
            "approval_principal_role": (
                self.authority_receipt.principal_role if self.authority_receipt else None
            ),
            "approval_receipt_hash": (
                self.authority_receipt.receipt_hash if self.authority_receipt else None
            ),
            "authority_attestation_id": (
                self.authority_verification.authority_attestation_id
                if self.authority_verification
                else None
            ),
            "authority_binding_hash": (
                self.authority_verification.authority_binding_hash
                if self.authority_verification
                else None
            ),
            "authority_verified_at": (
                self.authority_verification.authority_verified_at
                if self.authority_verification
                else None
            ),
            "verification_violations": list(self.verification_violations),
            "authentic_approval_verified": self.authentic_approval_verified,
            "modelled_constraint_classes": [
                constraint_class.value
                for constraint_class in self.modelled_constraint_classes
            ],
            "unmodelled_constraint_classes": [
                constraint_class.value
                for constraint_class in self.unmodelled_constraint_classes
            ],
            "acknowledged_constraint_classes": [
                constraint_class.value
                for constraint_class in self.acknowledged_constraint_classes
            ],
            "disclosure_policy_version_id": self.disclosure_policy_version_id,
            "disclosure_policy_label": self.disclosure_policy_label,
            "disclosure_policy_version": self.disclosure_policy_version,
            "disclosure_acknowledgement_id": self.disclosure_acknowledgement_id,
            "solver_problem_hash": self.solver_problem_hash,
            "selected_candidate_id": self.selected_candidate_id,
            "selected_action_signature": [
                list(item) for item in sorted(self.selected_action_signature)
            ],
            "selected_baseline_content_hash": self.selected_baseline_content_hash,
            "business_uat_status": (
                BUSINESS_UAT_VERIFIED
                if self.authentic_approval_verified
                else BUSINESS_UAT_UNVERIFIED
            ),
            "governance_status": (
                GOVERNED_ENABLED
                if self.authentic_approval_verified
                else GOVERNED_DISABLED
            ),
        }


@dataclass(frozen=True)
class ExecutionRecord:
    execution_id: str
    scenario_id: str
    actions: tuple[ActionOption, ...]
    executed_by: str
    executed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "scenario_id": self.scenario_id,
            "actions": [action.to_dict() for action in self.actions],
            "executed_by": self.executed_by,
            "executed_at": self.executed_at.isoformat(),
        }


@dataclass(frozen=True)
class OutcomeRecord:
    outcome_id: str
    scenario_id: str
    expected_gross_margin: float
    actual_gross_margin: float
    variance: float
    variance_pct: float
    observed_at: datetime
    source_snapshot_ids: tuple[str, ...]
    label_registry_payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome_id": self.outcome_id,
            "scenario_id": self.scenario_id,
            "expected_gross_margin": self.expected_gross_margin,
            "actual_gross_margin": self.actual_gross_margin,
            "variance": self.variance,
            "variance_pct": self.variance_pct,
            "observed_at": self.observed_at.isoformat(),
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "label_registry_payload": self.label_registry_payload,
        }


def _merge_snapshots(base: tuple[str, ...], *extra: str | None) -> tuple[str, ...]:
    merged: list[str] = list(base)
    for item in extra:
        if item and item not in merged:
            merged.append(item)
    return tuple(merged)


def _is_candidate_option(option: ActionOption) -> bool:
    return option.action is NetworkAction.OPEN or "defer_candidate_site" in option.notes


def _is_candidate_entity(options: Sequence[ActionOption]) -> bool:
    return any(_is_candidate_option(option) for option in options)


def _strip_lease_from_option(option: ActionOption) -> ActionOption:
    """Recover the base (pre-lease) option so re-evaluation is idempotent."""
    prior = option.lease_admissibility
    if prior is None:
        return option
    if prior.base_budget_cost is not None:
        base_cost = prior.base_budget_cost
    elif prior.adjusted_budget_cost is None:
        # A rejected evaluation never changed the option cost.
        base_cost = option.budget_cost
    else:
        # The pre-lease cost was not recorded with this evaluation. A delta
        # cannot reconstruct a cost the lease replaced (EXIT), and guessing 0.0
        # would erase a known value, so refuse instead of inventing one.
        raise ValueError(
            f"cannot restore pre-lease budget cost for {option.entity_id}:"
            f"{option.action.value}; lease evaluation lacks base_budget_cost"
        )
    if prior.base_source_snapshot_ids is not None:
        base_snapshots = prior.base_source_snapshot_ids
    else:
        # The pre-lease lineage was not recorded with this evaluation. The lease
        # snapshot id can equal a snapshot the option already carried, so
        # removing ids by name could delete original source lineage; keep the
        # recorded lineage rather than guess which ids the lease appended.
        base_snapshots = option.source_snapshot_ids
    return replace(
        option,
        budget_cost=base_cost,
        source_snapshot_ids=base_snapshots,
        lease_admissibility=None,
    )


def _strip_lease_from_options(raw_options: Sequence[ActionOption]) -> tuple[ActionOption, ...]:
    stripped: list[ActionOption] = []
    seen_from_leased: set[ActionOption] = set()
    for option in raw_options:
        base_option = _strip_lease_from_option(option)
        if option.lease_admissibility is not None:
            if base_option in seen_from_leased:
                continue
            seen_from_leased.add(base_option)
        stripped.append(base_option)
    return tuple(stripped)


def strip_lease_admissibility_from_options(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]],
) -> dict[str, tuple[ActionOption, ...]]:
    """Remove lease admissibility evaluations and surcharges from all scenario options."""
    return {
        entity_id: _strip_lease_from_options(options)
        for entity_id, options in options_by_entity.items()
    }


def apply_lease_admissibility_to_options(
    options_by_entity: Mapping[str, tuple[ActionOption, ...]],
    *,
    store_leases: Mapping[str, StoreLeaseContract] | None = None,
    candidate_leases: Mapping[str, CandidateSiteLeaseTerms] | None = None,
    planning_horizon: str | None = None,
    evaluation_date: date | None = None,
    max_overlap_days: int = DEFAULT_MAX_OVERLAP_DAYS,
    checker: LeaseAdmissibilityChecker | None = None,
) -> dict[str, tuple[ActionOption, ...]]:
    """Evaluate (or re-evaluate) lease admissibility for every entity option.

    Single source of truth shared by ``build_scenario_options`` and
    ``NetPlanService.update_scenario`` so horizon, constraint, or partial-entity
    updates never reuse stale lease evaluations or double-count lease surcharges.
    """
    _validate_evaluation_date(evaluation_date)
    if planning_horizon:
        horizon_start, horizon_end = parse_planning_horizon(planning_horizon)
        eval_date = evaluation_date or horizon_start
        if eval_date > horizon_end:
            raise ValueError(
                f"evaluation_date ({eval_date.isoformat()}) cannot be after "
                f"planning_horizon end ({horizon_end.isoformat()})"
            )
    elif evaluation_date is not None:
        eval_date = evaluation_date
        horizon_start = evaluation_date
        horizon_end = evaluation_date
    else:
        raise ValueError(
            "planning_horizon or evaluation_date is required when lease admissibility is active"
        )

    resolved_checker = checker or LeaseAdmissibilityChecker(
        max_overlap_days=max_overlap_days
    )
    lease_by_store: dict[str, StoreLeaseContract] = {}
    for key, contract in (store_leases or {}).items():
        if not isinstance(key, str) or key.strip() != contract.store_id.strip():
            raise ValueError(
                f"store_leases key {key!r} does not match contract store_id {contract.store_id!r}"
            )
        lease_by_store[contract.store_id.strip()] = contract
    lease_by_candidate: dict[str, CandidateSiteLeaseTerms] = {}
    for key, terms in (candidate_leases or {}).items():
        if not isinstance(key, str) or key.strip() != terms.candidate_site_id.strip():
            raise ValueError(
                f"candidate_leases key {key!r} does not match terms candidate_site_id {terms.candidate_site_id!r}"
            )
        lease_by_candidate[terms.candidate_site_id.strip()] = terms
    evaluated: dict[str, tuple[ActionOption, ...]] = {}

    def option_window(option: ActionOption) -> tuple[date, date]:
        if not option.period_key:
            return eval_date, horizon_end
        period_start, period_end = parse_planning_horizon(option.period_key)
        if period_start < horizon_start or period_end > horizon_end:
            raise ValueError(f"period_key {option.period_key!r} falls outside planning_horizon")
        # A pinned as-of date remains a lower bound, never silently rewound.
        period_eval = max(eval_date, period_start)
        if period_eval > period_end:
            raise ValueError(f"evaluation_date is after period_key {option.period_key!r} end")
        return period_eval, period_end

    for entity_id, raw_options in options_by_entity.items():
        base_options = _strip_lease_from_options(raw_options)
        is_candidate = _is_candidate_entity(base_options)
        by_period: dict[str, list[tuple[int, ActionOption]]] = {}
        for idx, opt in enumerate(base_options):
            by_period.setdefault(_normalized_period_key(opt.period_key), []).append((idx, opt))
        ordered_periods = sorted(by_period, key=_period_sort_key)

        expanded_by_index: list[list[ActionOption]] = [[] for _ in base_options]
        admissible_sites: set[str] = set() if is_candidate else {entity_id}
        structural_sites: set[str] = set() if is_candidate else {entity_id}

        for period_key in ordered_periods:
            active_candidates = admissible_sites if admissible_sites else structural_sites
            if not active_candidates:
                ordered_active_sites: list[str | None] = [None]
            elif entity_id in active_candidates:
                ordered_active_sites = [
                    entity_id,
                    *sorted(site for site in active_candidates if site != entity_id),
                ]
            else:
                ordered_active_sites = list(sorted(active_candidates))
            next_admissible: set[str] = set()
            next_structural: set[str] = set()

            for orig_idx, opt in by_period[period_key]:
                opt_eval_date, opt_horizon_end = option_window(opt)
                if opt.action is NetworkAction.OPEN:
                    target_site_id = (opt.destination_site_id or entity_id).strip()
                    open_site_lease = lease_by_candidate.get(target_site_id)
                    lease_eval = resolved_checker.evaluate_candidate_site(
                        open_site_lease,
                        evaluation_date=opt_eval_date,
                        horizon_end=opt_horizon_end,
                        entity_id=target_site_id,
                        base_open_cost=opt.budget_cost,
                    )
                    snapshots = _merge_snapshots(
                        opt.source_snapshot_ids,
                        open_site_lease.source_snapshot_id
                        if open_site_lease is not None
                        else None,
                    )
                    if target_site_id:
                        next_structural.add(target_site_id)
                        if lease_eval.is_admissible:
                            next_admissible.add(target_site_id)
                    expanded_by_index[orig_idx].append(
                        replace(
                            opt,
                            budget_cost=(
                                lease_eval.adjusted_budget_cost
                                if lease_eval.adjusted_budget_cost is not None
                                else opt.budget_cost
                            ),
                            source_snapshot_ids=snapshots,
                            lease_admissibility=replace(
                                lease_eval,
                                base_budget_cost=opt.budget_cost,
                                base_source_snapshot_ids=opt.source_snapshot_ids,
                            ),
                        )
                    )
                elif is_candidate and _is_candidate_defer_option(opt):
                    defer_site_id = (opt.destination_site_id or entity_id).strip()
                    defer_site_lease = lease_by_candidate.get(defer_site_id)
                    lease_eval = LeaseAdmissibilityResult(
                        entity_id=defer_site_id or entity_id,
                        action=opt.action,
                        status=LeaseAdmissibilityStatus.FEASIBLE,
                        fail_closed_triggered=False,
                        adjusted_budget_cost=0.0,
                        overlap_window_days=None,
                        reason="Defer candidate site; no lease commitment required.",
                        evidence_snapshot_id=(
                            defer_site_lease.source_snapshot_id
                            if defer_site_lease is not None
                            else "no-lease-commitment-defer"
                        ),
                        is_simulated=(
                            defer_site_lease.effective_is_simulated
                            if defer_site_lease is not None
                            else False
                        ),
                        lease_cost_delta=0.0,
                    )
                    snapshots = _merge_snapshots(
                        opt.source_snapshot_ids,
                        defer_site_lease.source_snapshot_id
                        if defer_site_lease is not None
                        else None,
                    )
                    next_structural.update(structural_sites)
                    next_admissible.update(admissible_sites)
                    expanded_by_index[orig_idx].append(
                        replace(
                            opt,
                            budget_cost=(
                                lease_eval.adjusted_budget_cost
                                if lease_eval.adjusted_budget_cost is not None
                                else opt.budget_cost
                            ),
                            source_snapshot_ids=snapshots,
                            lease_admissibility=replace(
                                lease_eval,
                                base_budget_cost=opt.budget_cost,
                                base_source_snapshot_ids=opt.source_snapshot_ids,
                            ),
                        )
                    )
                elif opt.action in {
                    NetworkAction.KEEP,
                    NetworkAction.IMPROVE,
                    NetworkAction.MOVE,
                    NetworkAction.EXIT,
                }:
                    for active_site in ordered_active_sites:
                        active_store_lease = (
                            lease_by_store.get(active_site)
                            if active_site is not None
                            else None
                        )
                        if opt.action is NetworkAction.KEEP:
                            lease_eval = resolved_checker.evaluate_existing_store(
                                active_store_lease,
                                NetworkAction.KEEP,
                                evaluation_date=opt_eval_date,
                                horizon_end=opt_horizon_end,
                                entity_id=active_site or entity_id,
                                base_keep_cost=opt.budget_cost,
                            )
                            snapshots = _merge_snapshots(
                                opt.source_snapshot_ids,
                                active_store_lease.source_snapshot_id
                                if active_store_lease is not None
                                else None,
                            )
                            if active_site is not None:
                                next_structural.add(active_site)
                                if lease_eval.is_admissible:
                                    next_admissible.add(active_site)
                        elif opt.action is NetworkAction.IMPROVE:
                            lease_eval = resolved_checker.evaluate_existing_store(
                                active_store_lease,
                                NetworkAction.IMPROVE,
                                evaluation_date=opt_eval_date,
                                horizon_end=opt_horizon_end,
                                entity_id=active_site or entity_id,
                                base_improve_cost=opt.budget_cost,
                            )
                            snapshots = _merge_snapshots(
                                opt.source_snapshot_ids,
                                active_store_lease.source_snapshot_id
                                if active_store_lease is not None
                                else None,
                            )
                            if active_site is not None:
                                next_structural.add(active_site)
                                if lease_eval.is_admissible:
                                    next_admissible.add(active_site)
                        elif opt.action is NetworkAction.MOVE:
                            dest_site_id = opt.destination_site_id
                            dest_lease = (
                                lease_by_candidate.get(dest_site_id)
                                if dest_site_id is not None
                                else None
                            )
                            source_label = active_site or entity_id
                            move_pair_id = (
                                f"{source_label} -> {dest_site_id}"
                                if dest_site_id
                                else f"{source_label} -> unassigned-destination"
                            )
                            lease_eval = resolved_checker.evaluate_move(
                                active_store_lease,
                                dest_lease,
                                evaluation_date=opt_eval_date,
                                horizon_end=opt_horizon_end,
                                entity_id=move_pair_id,
                                base_move_cost=opt.budget_cost,
                                max_overlap_days=max_overlap_days,
                            )
                            snapshots = _merge_snapshots(
                                opt.source_snapshot_ids,
                                active_store_lease.source_snapshot_id
                                if active_store_lease is not None
                                else None,
                                dest_lease.source_snapshot_id
                                if dest_lease is not None
                                else None,
                            )
                            if dest_site_id:
                                next_structural.add(dest_site_id)
                                if lease_eval.is_admissible:
                                    next_admissible.add(dest_site_id)
                        else:  # NetworkAction.EXIT
                            lease_eval = resolved_checker.evaluate_existing_store(
                                active_store_lease,
                                NetworkAction.EXIT,
                                evaluation_date=opt_eval_date,
                                horizon_end=opt_horizon_end,
                                entity_id=active_site or entity_id,
                            )
                            snapshots = _merge_snapshots(
                                opt.source_snapshot_ids,
                                active_store_lease.source_snapshot_id
                                if active_store_lease is not None
                                else None,
                            )
                        expanded_by_index[orig_idx].append(
                            replace(
                                opt,
                                budget_cost=(
                                    lease_eval.adjusted_budget_cost
                                    if lease_eval.adjusted_budget_cost is not None
                                    else opt.budget_cost
                                ),
                                source_snapshot_ids=snapshots,
                                lease_admissibility=replace(
                                    lease_eval,
                                    base_budget_cost=opt.budget_cost,
                                    base_source_snapshot_ids=opt.source_snapshot_ids,
                                ),
                            )
                        )
                else:  # pragma: no cover -- NetworkAction enum is exhaustive
                    raise ValueError(
                        f"unexpected action {opt.action.value} for {entity_id}"
                    )
            admissible_sites = next_admissible
            structural_sites = next_structural
        evaluated[entity_id] = tuple(
            opt for group in expanded_by_index for opt in group
        )

    return evaluated


def build_scenario_options(
    *,
    existing_stores: Sequence[ExistingStoreInput | Mapping[str, Any]] = (),
    candidate_sites: Sequence[CandidateSiteInput | Mapping[str, Any]] = (),
    store_leases: Mapping[str, StoreLeaseContract] | None = None,
    candidate_leases: Mapping[str, CandidateSiteLeaseTerms] | None = None,
    planning_horizon: str | None = None,
    evaluation_date: date | None = None,
    enforce_lease_admissibility: bool = False,
    max_overlap_days: int = DEFAULT_MAX_OVERLAP_DAYS,
    checker: LeaseAdmissibilityChecker | None = None,
) -> dict[str, tuple[ActionOption, ...]]:
    options_lists: dict[str, list[ActionOption]] = {}
    apply_lease = bool(
        enforce_lease_admissibility
        or store_leases is not None
        or candidate_leases is not None
    )

    for raw in existing_stores:
        store = raw if isinstance(raw, ExistingStoreInput) else ExistingStoreInput.from_mapping(raw)
        options_lists.setdefault(store.store_id, []).extend(
            (
                ActionOption(
                    entity_id=store.store_id,
                    action=NetworkAction.KEEP,
                    expected_gross_margin=store.baseline_gross_margin,
                    budget_cost=0.0,
                    risk_score=store.keep_risk,
                    capacity_delta=0,
                    period_key=store.period_key,
                    source_snapshot_ids=store.source_snapshot_ids,
                ),
                ActionOption(
                    entity_id=store.store_id,
                    action=NetworkAction.IMPROVE,
                    expected_gross_margin=_decimal_add(
                        store.baseline_gross_margin,
                        store.improve_gross_margin_uplift,
                    ),
                    budget_cost=store.improve_cost,
                    risk_score=store.improve_risk,
                    capacity_delta=0,
                    period_key=store.period_key,
                    source_snapshot_ids=store.source_snapshot_ids,
                ),
                ActionOption(
                    entity_id=store.store_id,
                    action=NetworkAction.MOVE,
                    expected_gross_margin=_decimal_add(
                        store.baseline_gross_margin,
                        store.move_gross_margin_uplift,
                    ),
                    budget_cost=store.move_cost,
                    risk_score=store.move_risk,
                    capacity_delta=0,
                    period_key=store.period_key,
                    source_snapshot_ids=store.source_snapshot_ids,
                    destination_site_id=store.move_destination_site_id,
                ),
                ActionOption(
                    entity_id=store.store_id,
                    action=NetworkAction.EXIT,
                    expected_gross_margin=0.0,
                    budget_cost=store.exit_cost,
                    risk_score=store.exit_risk,
                    capacity_delta=-store.current_capacity,
                    period_key=store.period_key,
                    source_snapshot_ids=store.source_snapshot_ids,
                ),
            )
        )

    for raw in candidate_sites:
        site = raw if isinstance(raw, CandidateSiteInput) else CandidateSiteInput.from_mapping(raw)
        options_lists.setdefault(site.candidate_site_id, []).extend(
            (
                ActionOption(
                    entity_id=site.candidate_site_id,
                    action=NetworkAction.OPEN,
                    expected_gross_margin=site.expected_gross_margin,
                    budget_cost=site.open_cost,
                    risk_score=site.risk_score,
                    capacity_delta=site.capacity_delta,
                    period_key=site.period_key,
                    source_snapshot_ids=site.source_snapshot_ids,
                ),
                ActionOption(
                    entity_id=site.candidate_site_id,
                    action=NetworkAction.KEEP,
                    expected_gross_margin=0.0,
                    budget_cost=0.0,
                    risk_score=0.0,
                    capacity_delta=0,
                    period_key=site.period_key,
                    source_snapshot_ids=site.source_snapshot_ids,
                    notes=("defer_candidate_site",),
                ),
            )
        )

    options = {entity_id: tuple(items) for entity_id, items in options_lists.items()}
    if options:
        _validate_option_domain(options)

    if not apply_lease:
        return options

    return apply_lease_admissibility_to_options(
        options,
        store_leases=store_leases,
        candidate_leases=candidate_leases,
        planning_horizon=planning_horizon,
        evaluation_date=evaluation_date,
        max_overlap_days=max_overlap_days,
        checker=checker,
    )


def build_outcome_record(
    *,
    scenario_id: str,
    solve_result: NetworkPlanSolveResult,
    actual_gross_margin: float,
    observed_at: datetime | None = None,
    source_snapshot_ids: Sequence[str] = (),
) -> OutcomeRecord:
    expected = solve_result.expected_gross_margin
    variance = round(actual_gross_margin - expected, 4)
    variance_pct = round(variance / expected, 6) if expected else 0.0
    payload = {
        "entity_id": scenario_id,
        "label_type": "netplan_realized_gross_margin",
        "expected_gross_margin": expected,
        "actual_gross_margin": actual_gross_margin,
        "variance": variance,
        "solver_version": solve_result.solver_version,
    }
    return OutcomeRecord(
        outcome_id=f"netplan-outcome-{uuid4()}",
        scenario_id=scenario_id,
        expected_gross_margin=expected,
        actual_gross_margin=actual_gross_margin,
        variance=variance,
        variance_pct=variance_pct,
        observed_at=observed_at or datetime.now(UTC),
        source_snapshot_ids=tuple(str(v) for v in source_snapshot_ids),
        label_registry_payload=payload,
    )


def _bounded(value: Any, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, float(value)))


__all__ = [
    "NETPLAN_FEATURE_VERSION",
    "NETPLAN_MODEL_VERSION",
    "NETPLAN_SOLVER_VERSION",
    "VALID_TRANSITIONS",
    "ApprovalRecord",
    "CandidateSiteInput",
    "ConstraintDisclosureAcknowledgement",
    "ExecutionRecord",
    "ExistingStoreInput",
    "InvalidNetPlanTransitionError",
    "NetPlanScenario",
    "NetPlanScenarioStatus",
    "OutcomeRecord",
    "ScenarioSolveRecord",
    "StatusTransition",
    "apply_lease_admissibility_to_options",
    "build_outcome_record",
    "build_scenario_options",
    "strip_lease_admissibility_from_options",
]
