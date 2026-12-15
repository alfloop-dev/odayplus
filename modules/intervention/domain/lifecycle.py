"""InterventionOps lifecycle domain model.

Implements the shared operational-intervention lifecycle (ODP-MOD-05) reused by
PriceOps, AdLift, promotion, CRM recall, maintenance and cleaning. The module is
deliberately treatment-agnostic: a single state machine, conflict policy,
observation window and evidence model serve every treatment type.

Canonical state machine (ODP-MOD-05 §7):

    CANDIDATE
      → ELIGIBILITY_CHECKING → ELIGIBLE | INELIGIBLE
      → ACTION_PROPOSED
      → CONFLICT_CHECKING            (overlap / contamination control, §4 ODP-FR-INTV-004)
      → PENDING_APPROVAL → APPROVED | REJECTED   (human approval, separated from execution)
      → EXECUTING → OBSERVING        (observation window opens at execution)
      → EVALUATING → COMPLETED       (mature outcome + Evidence Level attached)
      → CLOSED                       (operator disposition + optional follow-up)
      (STOPPED / ROLLED_BACK are terminal off-ramps from the active states)

Causal guardrails (ODP-ML-05 §2, §5, §6):

- Before/after is not causality. Effect can only be claimed once the observation
  window has matured (transactions / refunds / cost settled).
- A causal claim additionally requires a matched control group with a passing
  pre-trend check; otherwise the report stays descriptive.
- Evidence Level (L0–L5) is always attached so the UI never overstates certainty.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

from shared.governance.vocabularies import EvidenceLevel

POLICY_VERSION = "intervention-lifecycle-policy-v1"
FEATURE_VERSION = "intervention-feature-v1"
CALCULATION_VERSION = "intervention-action-outcome-v1"
MEASUREMENT_METHOD_DEFAULT = "panel_did"
BLOCKING_CONFOUNDER_KINDS = frozenset(
    {
        "concurrent_promotion",
        "promotion",
        "equipment_outage",
        "outage",
        "downtime",
        "overlapping_intervention",
        "contamination",
        "road_construction",
    }
)


class InterventionKind(StrEnum):
    """Treatment taxonomy (ODP-ML-05 §3)."""

    PRICE_CHANGE = "PRICE_CHANGE"
    AD_CAMPAIGN = "AD_CAMPAIGN"
    PROMOTION = "PROMOTION"
    CRM_RECALL = "CRM_RECALL"
    MAINTENANCE = "MAINTENANCE"
    CLEANING = "CLEANING"
    OPENING_CAMPAIGN = "OPENING_CAMPAIGN"
    EXTERNAL_SHOCK = "EXTERNAL_SHOCK"


class InterventionStatus(StrEnum):
    """Lifecycle states (ODP-MOD-05 §7)."""

    CANDIDATE = "CANDIDATE"
    ELIGIBILITY_CHECKING = "ELIGIBILITY_CHECKING"
    ELIGIBLE = "ELIGIBLE"
    INELIGIBLE = "INELIGIBLE"
    ACTION_PROPOSED = "ACTION_PROPOSED"
    CONFLICT_CHECKING = "CONFLICT_CHECKING"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTING = "EXECUTING"
    OBSERVING = "OBSERVING"
    EVALUATING = "EVALUATING"
    COMPLETED = "COMPLETED"
    CLOSED = "CLOSED"
    STOPPED = "STOPPED"
    ROLLED_BACK = "ROLLED_BACK"


# Terminal states never transition further. COMPLETED is deliberately *not*
# terminal: a matured outcome still awaits an operator close/follow-up decision
# (ODP-MOD-05 §7 close-out), which is what makes CLOSED the final resting state.
TERMINAL_STATUSES = frozenset(
    {
        InterventionStatus.INELIGIBLE,
        InterventionStatus.REJECTED,
        InterventionStatus.CLOSED,
        InterventionStatus.STOPPED,
        InterventionStatus.ROLLED_BACK,
    }
)


class CloseDisposition(StrEnum):
    """Operator disposition recorded when a completed case is closed (ODP-MOD-05 §7).

    - ``KEEP``     — effect was positive; keep the change, no follow-up needed.
    - ``REVERT``   — no / negative effect; the change was (or will be) undone.
    - ``ITERATE``  — inconclusive or change-channel; schedule a follow-up case.
    - ``ESCALATE`` — outcome needs higher-level review before any further action.
    """

    KEEP = "KEEP"
    REVERT = "REVERT"
    ITERATE = "ITERATE"
    ESCALATE = "ESCALATE"

# Statuses whose planned window still competes for a store's timeline, so a new
# intervention overlapping them is a contamination risk (ODP-ML-05 §7, §8.3).
ACTIVE_CONFLICT_STATUSES = frozenset(
    {
        InterventionStatus.ACTION_PROPOSED,
        InterventionStatus.CONFLICT_CHECKING,
        InterventionStatus.PENDING_APPROVAL,
        InterventionStatus.APPROVED,
        InterventionStatus.EXECUTING,
        InterventionStatus.OBSERVING,
        InterventionStatus.EVALUATING,
    }
)

# Active intervention statuses that are approved / executing / observing and thus
# permitted to be stopped or adjusted (ODP-FR-INTV-006). Pre-activation (CANDIDATE,
# ELIGIBLE, PENDING_APPROVAL, etc.), evaluation, completed, and terminal states
# are not active interventions.
ACTIVE_INTERVENTION_STATUSES = frozenset(
    {
        InterventionStatus.APPROVED,
        InterventionStatus.EXECUTING,
        InterventionStatus.OBSERVING,
    }
)


class PretrendStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class EvaluationMethod(StrEnum):
    NONE = "NONE"
    BEFORE_AFTER = "BEFORE_AFTER"
    MATCHED_BEFORE_AFTER = "MATCHED_BEFORE_AFTER"
    DID = "DID"
    SYNTHETIC_CONTROL = "SYNTHETIC_CONTROL"
    RCT = "RCT"


# Re-exported from the generated vocabulary so existing imports of
# `modules.intervention.domain.lifecycle.EvidenceLevel` keep working. It was
# previously declared here and again, identically, in
# modules/adlift/domain/incrementality.py.
_EVIDENCE_RANK: dict[EvidenceLevel, int] = {
    EvidenceLevel.L0_ANECDOTAL: 0,
    EvidenceLevel.L1_BEFORE_AFTER: 1,
    EvidenceLevel.L2_MATCHED_DESCRIPTIVE: 2,
    EvidenceLevel.L3_DID_VALIDATED: 3,
    EvidenceLevel.L4_RANDOMIZED: 4,
    EvidenceLevel.L5_POLICY_READY: 5,
}

# Minimum rank at which an effect / causal claim is permitted (ODP-ML-05 §5, CI-008).
EFFECT_CLAIM_MIN_RANK = 1  # L1: outcome observed over a matured window
CAUSAL_CLAIM_MIN_RANK = 3  # L3: matched control + passing pre-trend


class Recommendation(StrEnum):
    CONTINUE = "CONTINUE"
    SCALE = "SCALE"
    STOP = "STOP"
    CHANGE_CHANNEL = "CHANGE_CHANNEL"
    ADJUST = "ADJUST"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class ObservationWindowSpec:
    """Outcome + maturity window definition attached at case creation.

    ``outcome_window_days`` is the evaluation horizon; ``maturity_buffer_days``
    is the extra settle time for transactions, refunds and cost data before a
    label is mature (ODP-ML-05 §6). The concrete window (with ``opened_at``) is
    only instantiated at execution, so a window can never mature before its
    intervention has executed.
    """

    outcome_window_days: int
    maturity_buffer_days: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome_window_days": self.outcome_window_days,
            "maturity_buffer_days": self.maturity_buffer_days,
        }


# Default windows per treatment (ODP-ML-05 §6.2): (outcome_window_days, maturity_buffer_days).
DEFAULT_WINDOWS: dict[InterventionKind, ObservationWindowSpec] = {
    InterventionKind.PRICE_CHANGE: ObservationWindowSpec(21, 7),
    InterventionKind.AD_CAMPAIGN: ObservationWindowSpec(14, 7),
    InterventionKind.PROMOTION: ObservationWindowSpec(7, 7),
    InterventionKind.CRM_RECALL: ObservationWindowSpec(21, 7),
    InterventionKind.MAINTENANCE: ObservationWindowSpec(10, 3),
    InterventionKind.CLEANING: ObservationWindowSpec(21, 7),
    InterventionKind.OPENING_CAMPAIGN: ObservationWindowSpec(28, 7),
    InterventionKind.EXTERNAL_SHOCK: ObservationWindowSpec(28, 7),
}


def default_window_for(kind: InterventionKind) -> ObservationWindowSpec:
    return DEFAULT_WINDOWS.get(kind, ObservationWindowSpec(14, 7))


class InterventionError(ValueError):
    """Raised on an invalid lifecycle transition or a violated guardrail."""


@dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    checked_at: datetime
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "checked_at": self.checked_at.isoformat(),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class ConflictResult:
    has_conflict: bool
    checked_at: datetime
    conflicting_ids: tuple[str, ...] = ()
    conflicting_kinds: tuple[str, ...] = ()
    resolved: bool = False
    resolution_reason: str = ""

    @property
    def blocks_approval(self) -> bool:
        """An unresolved conflict blocks the case from reaching approval."""
        return self.has_conflict and not self.resolved

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_conflict": self.has_conflict,
            "checked_at": self.checked_at.isoformat(),
            "conflicting_ids": list(self.conflicting_ids),
            "conflicting_kinds": list(self.conflicting_kinds),
            "resolved": self.resolved,
            "resolution_reason": self.resolution_reason,
            "blocks_approval": self.blocks_approval,
        }


@dataclass(frozen=True)
class ApprovalRecord:
    """Decision output contract (ODP-MOD-05 §5.1.2)."""

    approved: bool
    actor_id: str
    decision_reason: str
    approved_at: datetime
    policy_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "actor_id": self.actor_id,
            "decision_reason": self.decision_reason,
            "approved_at": self.approved_at.isoformat(),
            "policy_version": self.policy_version,
        }


@dataclass(frozen=True)
class ExecutionRecord:
    """Execution output contract (ODP-MOD-05 §5.1.3)."""

    execution_id: str
    executor: str
    executed_at: datetime
    status: str
    correlation_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "executor": self.executor,
            "executed_at": self.executed_at.isoformat(),
            "status": self.status,
            "correlation_id": self.correlation_id,
        }


@dataclass(frozen=True)
class ObservationWindow:
    """Concrete observation window, opened at execution time.

    ``maturity_time`` (the label maturity time) is always strictly after
    ``opened_at`` because both window lengths are positive, so a window can never
    be mature before its intervention executes.
    """

    opened_at: datetime
    outcome_window_days: int
    maturity_buffer_days: int

    @property
    def outcome_window_end(self) -> datetime:
        return self.opened_at + timedelta(days=self.outcome_window_days)

    @property
    def maturity_time(self) -> datetime:
        return self.outcome_window_end + timedelta(days=self.maturity_buffer_days)

    def is_mature(self, *, now: datetime) -> bool:
        return now >= self.maturity_time

    def to_dict(self) -> dict[str, Any]:
        return {
            "opened_at": self.opened_at.isoformat(),
            "outcome_window_days": self.outcome_window_days,
            "maturity_buffer_days": self.maturity_buffer_days,
            "outcome_window_end": self.outcome_window_end.isoformat(),
            "label_maturity_time": self.maturity_time.isoformat(),
        }


@dataclass(frozen=True)
class ConfounderEvent:
    """Confounding event overlapping an intervention observation window.

    Records concurrent promotions, equipment outages, road construction, or
    overlapping treatments so causal claims can be blocked and audited.
    """

    event_id: str
    kind: str
    store_id: str
    started_at: datetime
    ended_at: datetime
    severity: str = "blocking"
    source_ref: str = ""
    description: str = ""

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return windows_overlap(self.started_at, self.ended_at, start, end)

    @property
    def is_blocking(self) -> bool:
        return (
            self.severity.lower() == "blocking"
            or self.kind.lower() in BLOCKING_CONFOUNDER_KINDS
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "store_id": self.store_id,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "severity": self.severity,
            "source_ref": self.source_ref,
            "description": self.description,
            "is_blocking": self.is_blocking,
        }


@dataclass(frozen=True)
class ActionExposure:
    """Exposure metadata linking a PriceOps or AdLift action to its target cohort."""

    source_module: str
    action_ref: str
    action_version: str
    execution_id: str
    tenant_id: str | None = None
    treatment_store_ids: tuple[str, ...] = ()
    exposure_start: datetime | None = None
    exposure_end: datetime | None = None
    exposed_units: int = 0
    ad_spend: float = 0.0
    dataset_version: str = ""
    source_snapshot_ids: tuple[str, ...] = ()
    external_delivery_executed: bool = False
    exploration_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_module": self.source_module,
            "action_ref": self.action_ref,
            "action_version": self.action_version,
            "execution_id": self.execution_id,
            "tenant_id": self.tenant_id,
            "treatment_store_ids": list(self.treatment_store_ids),
            "exposure_start": self.exposure_start.isoformat() if self.exposure_start else None,
            "exposure_end": self.exposure_end.isoformat() if self.exposure_end else None,
            "exposed_units": self.exposed_units,
            "ad_spend": self.ad_spend,
            "dataset_version": self.dataset_version,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "external_delivery_executed": self.external_delivery_executed,
            "exploration_enabled": self.exploration_enabled,
        }


@dataclass(frozen=True)
class ControlGroupSpec:
    """Matched control cohort metadata attached to a measured outcome."""

    control_store_ids: tuple[str, ...] = ()
    matched_pairs: tuple[tuple[str, str], ...] = ()
    matching_method: str = ""
    pretrend_status: PretrendStatus = PretrendStatus.INCONCLUSIVE

    def overlaps_treatment(self, treatment_store_ids: tuple[str, ...]) -> bool:
        return bool(set(self.control_store_ids) & set(treatment_store_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_store_ids": list(self.control_store_ids),
            "matched_pairs": [list(pair) for pair in self.matched_pairs],
            "matching_method": self.matching_method,
            "pretrend_status": self.pretrend_status.value,
        }


@dataclass(frozen=True)
class InterventionOutcome:
    """Raw measured outcome (ODP-MOD-05 §5.1.4, ODP-ML-05 §15.2)."""

    collected_at: datetime
    incremental_revenue: float
    incremental_gross_margin: float
    has_control_group: bool
    pretrend_status: PretrendStatus
    treatment_store_count: int
    control_store_count: int
    evaluation_method: EvaluationMethod
    randomized: bool = False
    ad_spend: float = 0.0
    measurement_method: str = MEASUREMENT_METHOD_DEFAULT
    action_ref: str = ""
    action_version: str = ""
    source_module: str = "intervention"
    tenant_id: str | None = None
    exposure: ActionExposure | None = None
    treatment_store_ids: tuple[str, ...] = ()
    control_store_ids: tuple[str, ...] = ()
    control_group: ControlGroupSpec | None = None
    confounders: tuple[ConfounderEvent, ...] = ()
    source_snapshot_ids: tuple[str, ...] = ()
    dataset_version: str = ""
    calculation_version: str = CALCULATION_VERSION
    report_id: str | None = None
    report_version: int | None = None
    evidence_assessable: bool = True
    insufficiency_reason: str | None = None
    idempotency_key: str | None = None
    source_outcome_window: tuple[datetime, datetime] | None = None
    source_label_maturity_time: datetime | None = None
    source_record_sha256: str = ""

    def observation_period(self, window: ObservationWindow) -> tuple[datetime, datetime, datetime]:
        """Preserve the measured period without shortening either maturity gate."""
        start, end = self.source_outcome_window or (window.opened_at, window.outcome_window_end)
        maturity = max(window.maturity_time, end, self.source_label_maturity_time or end)
        return start, end, maturity

    @property
    def control_disqualification_reasons(self) -> tuple[str, ...]:
        """One population rule for qualification, evidence, labels and audit."""
        reasons = []
        if not self.has_control_group:
            reasons.append("no_control_group")
        elif self.control_store_count <= 0 or (
            self.control_group is not None and not self.control_group.control_store_ids
        ):
            reasons.append("empty_control_group")
        controls = set(self.control_store_ids)
        if self.control_group is not None:
            controls.update(self.control_group.control_store_ids)
        if controls & set(self.treatment_store_ids):
            reasons.append("control_overlaps_treatment")
        return tuple(reasons)

    @property
    def has_valid_control_group(self) -> bool:
        return not self.control_disqualification_reasons

    @property
    def iromi(self) -> float | None:
        """Incremental ROMI = Incremental GM / Ad Spend (ODP-ML-05 §4)."""
        if self.ad_spend <= 0:
            return None
        return self.incremental_gross_margin / self.ad_spend

    def to_dict(self) -> dict[str, Any]:
        return {
            "collected_at": self.collected_at.isoformat(),
            "incremental_revenue": self.incremental_revenue,
            "incremental_gross_margin": self.incremental_gross_margin,
            "has_control_group": self.has_control_group,
            "pretrend_status": self.pretrend_status.value,
            "treatment_store_count": self.treatment_store_count,
            "control_store_count": self.control_store_count,
            "evaluation_method": self.evaluation_method.value,
            "randomized": self.randomized,
            "ad_spend": self.ad_spend,
            "iromi": self.iromi,
            "measurement_method": self.measurement_method,
            "action_ref": self.action_ref,
            "action_version": self.action_version,
            "source_module": self.source_module,
            "tenant_id": self.tenant_id,
            "exposure": self.exposure.to_dict() if self.exposure else None,
            "treatment_store_ids": list(self.treatment_store_ids),
            "control_store_ids": list(self.control_store_ids),
            "control_group": self.control_group.to_dict() if self.control_group else None,
            "confounders": [c.to_dict() for c in self.confounders],
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "dataset_version": self.dataset_version,
            "calculation_version": self.calculation_version,
            "report_id": self.report_id,
            "report_version": self.report_version,
            "evidence_assessable": self.evidence_assessable,
            "insufficiency_reason": self.insufficiency_reason,
            "idempotency_key": self.idempotency_key,
            "source_outcome_window": (
                [time.isoformat() for time in self.source_outcome_window]
                if self.source_outcome_window else None
            ),
            "source_label_maturity_time": (
                self.source_label_maturity_time.isoformat()
                if self.source_label_maturity_time else None
            ),
            "source_record_sha256": self.source_record_sha256,
        }


@dataclass(frozen=True)
class EffectEvaluation:
    """Effect evaluation + evidence (ODP-ML-05 §18)."""

    evaluated_at: datetime
    evidence_level: EvidenceLevel
    can_claim_effect: bool
    can_claim_causal: bool
    incremental_revenue: float
    incremental_gross_margin: float
    iromi: float | None
    evaluation_method: EvaluationMethod
    pretrend_status: PretrendStatus
    recommendation: Recommendation
    observation_mature: bool
    limitations: tuple[str, ...] = ()
    outcome_qualified: bool = False
    disqualification_reasons: tuple[str, ...] = ()
    action_ref: str = ""
    action_version: str = ""
    source_module: str = "intervention"
    tenant_id: str | None = None
    control_store_ids: tuple[str, ...] = ()
    confounders: tuple[ConfounderEvent, ...] = ()
    source_snapshot_ids: tuple[str, ...] = ()
    dataset_version: str = ""
    calculation_version: str = CALCULATION_VERSION
    report_id: str | None = None
    report_version: int | None = None
    audit_event_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at.isoformat(),
            "evidence_level": self.evidence_level.value,
            "can_claim_effect": self.can_claim_effect,
            "can_claim_causal": self.can_claim_causal,
            "incremental_revenue": self.incremental_revenue,
            "incremental_gross_margin": self.incremental_gross_margin,
            "iromi": self.iromi,
            "evaluation_method": self.evaluation_method.value,
            "pretrend_status": self.pretrend_status.value,
            "recommendation": self.recommendation.value,
            "observation_mature": self.observation_mature,
            "limitations": list(self.limitations),
            "outcome_qualified": self.outcome_qualified,
            "disqualification_reasons": list(self.disqualification_reasons),
            "action_ref": self.action_ref,
            "action_version": self.action_version,
            "source_module": self.source_module,
            "tenant_id": self.tenant_id,
            "control_store_ids": list(self.control_store_ids),
            "confounders": [c.to_dict() for c in self.confounders],
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "dataset_version": self.dataset_version,
            "calculation_version": self.calculation_version,
            "report_id": self.report_id,
            "report_version": self.report_version,
            "audit_event_id": self.audit_event_id,
        }


@dataclass(frozen=True)
class CloseRecord:
    """Close-out + follow-up disposition (ODP-MOD-05 §7 close-out).

    The operator reviews the matured effect and its recommendation, then records
    a disposition and, when the recommendation warrants iterating, links the
    follow-up intervention that continues the loop. ``recommendation`` snapshots
    the effect recommendation at close so the audit trail is self-contained.
    """

    disposition: CloseDisposition
    actor: str
    reason: str
    closed_at: datetime
    policy_version: str
    recommendation: str = ""
    follow_up_intervention_id: str | None = None

    @property
    def has_follow_up(self) -> bool:
        return self.follow_up_intervention_id is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "disposition": self.disposition.value,
            "actor": self.actor,
            "reason": self.reason,
            "closed_at": self.closed_at.isoformat(),
            "policy_version": self.policy_version,
            "recommendation": self.recommendation,
            "follow_up_intervention_id": self.follow_up_intervention_id,
            "has_follow_up": self.has_follow_up,
        }


@dataclass(frozen=True)
class LabelRecord:
    """Label written back to the Label Registry for ForecastOps consumption.

    Intervened periods must be excluded from (or marked in) the organic forecast
    baseline so the model never learns an intervention effect as seasonality
    (ODP-MOD-05 AC-05-05).
    """

    intervention_id: str
    store_id: str
    treatment_type: str
    outcome_window_start: datetime
    outcome_window_end: datetime
    label_maturity_time: datetime
    is_mature: bool
    evidence_level: EvidenceLevel
    incremental_revenue: float
    incremental_gross_margin: float
    iromi: float | None
    measurement_method: str
    can_claim_effect: bool
    can_claim_causal: bool
    exclude_from_baseline: bool = True
    written_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    action_ref: str = ""
    action_version: str = ""
    source_module: str = "intervention"
    tenant_id: str | None = None
    control_store_ids: tuple[str, ...] = ()
    confounders: tuple[ConfounderEvent, ...] = ()
    source_snapshot_ids: tuple[str, ...] = ()
    dataset_version: str = ""
    policy_version: str = POLICY_VERSION
    calculation_version: str = CALCULATION_VERSION
    outcome_qualified: bool = False
    disqualification_reasons: tuple[str, ...] = ()
    report_id: str | None = None
    report_version: int | None = None
    audit_event_id: str = ""
    correlation_id: str = ""
    external_delivery_executed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "intervention_id": self.intervention_id,
            "store_id": self.store_id,
            "treatment_type": self.treatment_type,
            "outcome_window": {
                "start": self.outcome_window_start.isoformat(),
                "end": self.outcome_window_end.isoformat(),
            },
            "label_maturity_time": self.label_maturity_time.isoformat(),
            "is_mature": self.is_mature,
            "evidence_level": self.evidence_level.value,
            "incremental_revenue": self.incremental_revenue,
            "incremental_gross_margin": self.incremental_gross_margin,
            "iromi": self.iromi,
            "measurement_method": self.measurement_method,
            "can_claim_effect": self.can_claim_effect,
            "can_claim_causal": self.can_claim_causal,
            "exclude_from_baseline": self.exclude_from_baseline,
            "written_at": self.written_at.isoformat(),
            "action_ref": self.action_ref,
            "action_version": self.action_version,
            "source_module": self.source_module,
            "tenant_id": self.tenant_id,
            "control_store_ids": list(self.control_store_ids),
            "confounders": [c.to_dict() for c in self.confounders],
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "dataset_version": self.dataset_version,
            "policy_version": self.policy_version,
            "calculation_version": self.calculation_version,
            "outcome_qualified": self.outcome_qualified,
            "disqualification_reasons": list(self.disqualification_reasons),
            "report_id": self.report_id,
            "report_version": self.report_version,
            "audit_event_id": self.audit_event_id,
            "correlation_id": self.correlation_id,
            "external_delivery_executed": self.external_delivery_executed,
        }


@dataclass(frozen=True)
class AdjustmentRecord:
    """Lineage and audit record for an adjusted intervention (ODP-FR-INTV-006).

    When an active intervention is adjusted under the candidate stop-plus-recreate
    workflow (ODP-FR-INTV-006 technical readiness), this record links the predecessor
    and replacement with reasons, actor, timestamp, policy version, and rollback
    plan to preserve clean observation windows and causal attribution.
    """

    predecessor_id: str
    replacement_id: str
    actor: str
    reason: str
    adjusted_at: datetime
    policy_version: str
    rollback_plan: str | dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "predecessor_id": self.predecessor_id,
            "replacement_id": self.replacement_id,
            "actor": self.actor,
            "reason": self.reason,
            "adjusted_at": self.adjusted_at.isoformat(),
            "policy_version": self.policy_version,
            "rollback_plan": self.rollback_plan,
        }


@dataclass(frozen=True)
class InterventionTransition:
    from_status: InterventionStatus
    to_status: InterventionStatus
    actor: str
    action: str
    reason: str
    at: datetime
    correlation_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "actor": self.actor,
            "action": self.action,
            "reason": self.reason,
            "at": self.at.isoformat(),
            "correlation_id": self.correlation_id,
        }


@dataclass(frozen=True)
class Intervention:
    """The intervention case aggregate."""

    intervention_id: str
    store_id: str
    kind: InterventionKind
    status: InterventionStatus
    trigger_ref: str
    expected_outcome: str
    planned_start: datetime
    planned_end: datetime
    window_spec: ObservationWindowSpec
    created_by: str
    created_at: datetime
    policy_version: str = POLICY_VERSION
    action_spec: dict[str, Any] = field(default_factory=dict)
    eligibility: EligibilityResult | None = None
    conflict: ConflictResult | None = None
    approval: ApprovalRecord | None = None
    execution: ExecutionRecord | None = None
    observation_window: ObservationWindow | None = None
    outcome: InterventionOutcome | None = None
    effect: EffectEvaluation | None = None
    close: CloseRecord | None = None
    assigned_to: str | None = None
    assigned_at: datetime | None = None
    assigned_by: str | None = None
    assignment_role: str | None = None
    predecessor_id: str | None = None
    replacement_id: str | None = None
    adjustment: AdjustmentRecord | None = None
    version: int = 1
    history: tuple[InterventionTransition, ...] = ()

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def effective_window_end(self) -> datetime:
        """Window end used for overlap detection: extends through the maturity
        time once a real observation window exists (cooldown contamination)."""
        if self.observation_window is not None:
            return max(self.planned_end, self.observation_window.maturity_time)
        return self.planned_end

    def exposure_period(self) -> tuple[datetime, datetime] | None:
        """When the executed treatment was actually in force at its store.

        Stopping or rolling back ends an exposure; it does not undo the days
        already run. A treatment stopped before it started was never exposed.
        """
        if self.execution is None or self.observation_window is None:
            return None
        start = self.observation_window.opened_at
        end = max(self.planned_end, self.observation_window.outcome_window_end)
        if self.status in {InterventionStatus.STOPPED, InterventionStatus.ROLLED_BACK}:
            end = next((t.at for t in self.history if t.to_status is self.status), end)
        return (start, end) if start <= end else None

    def with_transition(
        self,
        *,
        to_status: InterventionStatus,
        actor: str,
        action: str,
        reason: str,
        correlation_id: str = "",
        **updates: Any,
    ) -> Intervention:
        transition = InterventionTransition(
            from_status=self.status,
            to_status=to_status,
            actor=actor,
            action=action,
            reason=reason,
            at=datetime.now(UTC),
            correlation_id=correlation_id,
        )
        new_version = updates.pop("version", self.version + 1)
        return replace(
            self,
            status=to_status,
            version=new_version,
            history=(*self.history, transition),
            **updates,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "intervention_id": self.intervention_id,
            "store_id": self.store_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "trigger_ref": self.trigger_ref,
            "expected_outcome": self.expected_outcome,
            "planned_start": self.planned_start.isoformat(),
            "planned_end": self.planned_end.isoformat(),
            "window_spec": self.window_spec.to_dict(),
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat(),
            "policy_version": self.policy_version,
            "action_spec": dict(self.action_spec),
            "eligibility": self.eligibility.to_dict() if self.eligibility else None,
            "conflict": self.conflict.to_dict() if self.conflict else None,
            "approval": self.approval.to_dict() if self.approval else None,
            "execution": self.execution.to_dict() if self.execution else None,
            "observation_window": (
                self.observation_window.to_dict() if self.observation_window else None
            ),
            "outcome": self.outcome.to_dict() if self.outcome else None,
            "effect": self.effect.to_dict() if self.effect else None,
            "close": self.close.to_dict() if self.close else None,
            "assigned_to": self.assigned_to,
            "assigned_at": self.assigned_at.isoformat() if self.assigned_at else None,
            "assigned_by": self.assigned_by,
            "assignment_role": self.assignment_role,
            "predecessor_id": self.predecessor_id,
            "replacement_id": self.replacement_id,
            "adjustment": self.adjustment.to_dict() if self.adjustment else None,
            "version": self.version,
            "history": [transition.to_dict() for transition in self.history],
        }


def new_intervention(
    *,
    store_id: str,
    kind: InterventionKind,
    trigger_ref: str,
    expected_outcome: str,
    planned_start: datetime,
    planned_end: datetime,
    created_by: str,
    window_spec: ObservationWindowSpec | None = None,
    action_spec: dict[str, Any] | None = None,
    policy_version: str = POLICY_VERSION,
    intervention_id: str | None = None,
    predecessor_id: str | None = None,
    replacement_id: str | None = None,
    adjustment: AdjustmentRecord | None = None,
) -> Intervention:
    """Create a CANDIDATE intervention.

    AC-05-01: every intervention is created with a start time, an end time, an
    observation-window definition and an outcome definition.
    """
    if planned_end <= planned_start:
        raise InterventionError("planned_end must be after planned_start")
    if not expected_outcome.strip():
        raise InterventionError("expected_outcome (outcome definition) is required")
    return Intervention(
        intervention_id=intervention_id or str(uuid4()),
        store_id=store_id,
        kind=kind,
        status=InterventionStatus.CANDIDATE,
        trigger_ref=trigger_ref,
        expected_outcome=expected_outcome,
        planned_start=planned_start,
        planned_end=planned_end,
        window_spec=window_spec or default_window_for(kind),
        created_by=created_by,
        created_at=datetime.now(UTC),
        policy_version=policy_version,
        action_spec=dict(action_spec or {}),
        predecessor_id=predecessor_id,
        replacement_id=replacement_id,
        adjustment=adjustment,
    )


def windows_overlap(
    start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime
) -> bool:
    return start_a <= end_b and start_b <= end_a


def detect_conflicts(
    candidate: Intervention, others: list[Intervention]
) -> tuple[Intervention, ...]:
    """Same-store interventions whose effective window overlaps the candidate's.

    Overlapping interventions contaminate one another's outcome attribution
    (ODP-ML-05 §7, §8.3), so they must be surfaced — never silently overwritten
    (ODP-MOD-05 AC-05-02 / ODP-ML-05 CI-003).
    """
    conflicts: list[Intervention] = []
    for other in others:
        if other.intervention_id == candidate.intervention_id:
            continue
        if other.store_id != candidate.store_id:
            continue
        if other.status not in ACTIVE_CONFLICT_STATUSES:
            continue
        if windows_overlap(
            candidate.planned_start,
            candidate.effective_window_end(),
            other.planned_start,
            other.effective_window_end(),
        ):
            conflicts.append(other)
    return tuple(conflicts)


def resolve_evidence_level(
    *,
    mature: bool,
    outcome: InterventionOutcome,
    replicated: bool = False,
    has_confounders: bool = False,
    evidence_assessable: bool = True,
) -> EvidenceLevel:
    """Map outcome conditions to an Evidence Level (ODP-ML-05 §5, §8.3).

    - Not mature or unassessable → L0: immature evidence is anecdotal.
    - No valid control group → at most L1 (before/after).
    - Control but pre-trend not passing or active confounders → at most L2.
    - Control + passing pre-trend + no confounders → L3, or L4 if randomized.
    - Replicated / policy-ready can promote L3/L4 to L5.
    """
    if not mature or not evidence_assessable:
        return EvidenceLevel.L0_ANECDOTAL
    if not outcome.has_valid_control_group:
        return EvidenceLevel.L1_BEFORE_AFTER
    if outcome.pretrend_status is not PretrendStatus.PASS or has_confounders:
        return EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    base = EvidenceLevel.L4_RANDOMIZED if outcome.randomized else EvidenceLevel.L3_DID_VALIDATED
    if replicated:
        return EvidenceLevel.L5_POLICY_READY
    return base


def evidence_rank(level: EvidenceLevel) -> int:
    return _EVIDENCE_RANK[level]


def can_claim_effect(level: EvidenceLevel) -> bool:
    return evidence_rank(level) >= EFFECT_CLAIM_MIN_RANK


def can_claim_causal(level: EvidenceLevel) -> bool:
    return evidence_rank(level) >= CAUSAL_CLAIM_MIN_RANK


__all__ = [
    "ACTIVE_CONFLICT_STATUSES",
    "ACTIVE_INTERVENTION_STATUSES",
    "BLOCKING_CONFOUNDER_KINDS",
    "CALCULATION_VERSION",
    "CAUSAL_CLAIM_MIN_RANK",
    "DEFAULT_WINDOWS",
    "EFFECT_CLAIM_MIN_RANK",
    "FEATURE_VERSION",
    "MEASUREMENT_METHOD_DEFAULT",
    "POLICY_VERSION",
    "TERMINAL_STATUSES",
    "ActionExposure",
    "AdjustmentRecord",
    "ApprovalRecord",
    "CloseDisposition",
    "CloseRecord",
    "ConflictResult",
    "ConfounderEvent",
    "ControlGroupSpec",
    "EffectEvaluation",
    "EligibilityResult",
    "EvaluationMethod",
    "EvidenceLevel",
    "ExecutionRecord",
    "Intervention",
    "InterventionError",
    "InterventionKind",
    "InterventionOutcome",
    "InterventionStatus",
    "InterventionTransition",
    "LabelRecord",
    "ObservationWindow",
    "ObservationWindowSpec",
    "PretrendStatus",
    "Recommendation",
    "can_claim_causal",
    "can_claim_effect",
    "default_window_for",
    "detect_conflicts",
    "evidence_rank",
    "new_intervention",
    "resolve_evidence_level",
    "windows_overlap",
]
