"""InterventionOps lifecycle workflow engine.

A single state machine drives every treatment type (price, ad, promotion, CRM,
maintenance, cleaning). It enforces the ODP-MOD-05 / ODP-ML-05 guardrails:

- approval and execution are separate steps (no optimistic auto-execution);
- an unresolved conflict blocks approval (overlap is surfaced, never silently
  overwritten);
- the observation window only opens at execution, so it can never mature early;
- effect / causal claims are gated on observation maturity and a valid control
  group, and every evaluation carries an Evidence Level;
- a matured effect evaluation writes a label back to the Label Registry so
  ForecastOps can exclude or mark the intervened period.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from math import isfinite
from typing import Any, Protocol
from uuid import uuid4

from modules.intervention.application.approval_contract import require_positive_intervention_version
from modules.intervention.application.lifecycle_command_contract import _VerifiedLifecycleTransition
from modules.intervention.domain.lifecycle import (
    ACTIVE_INTERVENTION_STATUSES,
    CALCULATION_VERSION,
    POLICY_VERSION,
    ActionExposure,
    AdjustmentRecord,
    ApprovalRecord,
    CloseDisposition,
    CloseRecord,
    ConflictResult,
    ConfounderEvent,
    ControlGroupSpec,
    EffectEvaluation,
    EligibilityResult,
    EvaluationMethod,
    ExecutionRecord,
    Intervention,
    InterventionError,
    InterventionKind,
    InterventionOutcome,
    InterventionStatus,
    LabelRecord,
    ObservationWindow,
    ObservationWindowSpec,
    PretrendStatus,
    Recommendation,
    can_claim_causal,
    can_claim_effect,
    detect_conflicts,
    new_intervention,
    resolve_evidence_level,
    windows_overlap,
)
from modules.intervention.infrastructure.repositories import (
    InMemoryInterventionRepository,
)
from shared.audit import AuditEvent, InMemoryAuditLog

# iROMI below break-even (incremental GM < ad spend) is a change-channel / stop
# signal for ad campaigns (ODP-ML-05 §15.3).
IROMI_BREAKEVEN = 1.0


class LabelRegistryHook(Protocol):
    def __call__(self, label: LabelRecord) -> None: ...


@dataclass(frozen=True)
class AdjustmentOutcome:
    """Outcome contract for an intervention adjustment (ODP-FR-INTV-006)."""

    original: Intervention
    replacement: Intervention
    audit_event_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_intervention_id": self.original.intervention_id,
            "original_status": self.original.status.value,
            "replacement_intervention_id": self.replacement.intervention_id,
            "replacement_status": self.replacement.status.value,
            "audit_event_id": self.audit_event_id,
            "original": self.original.to_dict(),
            "replacement": self.replacement.to_dict(),
        }


@dataclass(frozen=True)
class EffectEvaluationOutcome:
    intervention: Intervention
    effect: EffectEvaluation
    label: LabelRecord
    audit_event_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "intervention_id": self.intervention.intervention_id,
            "status": self.intervention.status.value,
            "effect": self.effect.to_dict(),
            "label": self.label.to_dict(),
            "audit_event_id": self.audit_event_id,
            "intervention": self.intervention.to_dict(),
        }


@dataclass(frozen=True)
class ActionOutcomeReadback:
    """Repository-backed readback joining action, outcome, label, and audit."""

    intervention: Intervention
    outcome: InterventionOutcome | None
    effect: EffectEvaluation | None
    label: LabelRecord | None
    audit_events: tuple[AuditEvent, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "intervention_id": self.intervention.intervention_id,
            "store_id": self.intervention.store_id,
            "kind": self.intervention.kind.value,
            "status": self.intervention.status.value,
            "policy_version": self.intervention.policy_version,
            "observation_window": (
                self.intervention.observation_window.to_dict()
                if self.intervention.observation_window
                else None
            ),
            "outcome": self.outcome.to_dict() if self.outcome else None,
            "effect": self.effect.to_dict() if self.effect else None,
            "label": self.label.to_dict() if self.label else None,
            "audit_events": [event.to_dict() for event in self.audit_events],
        }


def _dedupe_str_tuple(items: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.append(text)
    return tuple(seen)


def _merge_confounders(
    *groups: Iterable[ConfounderEvent],
) -> tuple[ConfounderEvent, ...]:
    merged: dict[str, ConfounderEvent] = {}
    for group in groups:
        for item in group:
            merged[item.event_id] = item
    return tuple(merged.values())


def _recommend(
    *,
    kind: InterventionKind,
    claim_effect: bool,
    incremental_gross_margin: float,
    iromi: float | None,
    outcome_qualified: bool = True,
) -> Recommendation:
    if not claim_effect or not outcome_qualified:
        return Recommendation.INCONCLUSIVE
    if incremental_gross_margin <= 0:
        return Recommendation.STOP
    if kind is InterventionKind.AD_CAMPAIGN and iromi is not None and iromi < IROMI_BREAKEVEN:
        return Recommendation.CHANGE_CHANNEL
    if incremental_gross_margin > 0 and iromi is not None and iromi >= 2 * IROMI_BREAKEVEN:
        return Recommendation.SCALE
    return Recommendation.CONTINUE


def _locked_outcome_evaluation(method):
    """Re-enter the original canonical authority before any native evaluation."""
    @wraps(method)
    def locked(self, intervention_id, **kwargs):
        initial = self._require(intervention_id)
        if "campaign_budget_binding" not in initial.action_spec:
            with self.priceops_source_context(intervention_id):
                return method(self, intervention_id, **kwargs)
        authority = self.campaign_budget_authority
        if authority is None:
            raise InterventionError("canonical campaign authority required for bound case")
        from modules.adlift.domain.campaign import (
            CampaignConflict,
            CampaignForbidden,
            CampaignNotFound,
            CampaignUnavailable,
        )
        try:
            with authority.outcome_write_context(self, intervention_id, tenant_id=kwargs.get("tenant_id")):
                return method(self, intervention_id, **kwargs)
        except (CampaignConflict, CampaignForbidden, CampaignNotFound, CampaignUnavailable) as exc:
            raise InterventionError(str(exc)) from exc
    return locked


class InterventionWorkflow:
    """State machine for the shared intervention lifecycle."""

    def __init__(
        self,
        *,
        repository: InMemoryInterventionRepository | None = None,
        audit_log: InMemoryAuditLog | None = None,
        label_hooks: Iterable[LabelRegistryHook] | None = None,
        policy_version: str = POLICY_VERSION,
        campaign_budget_authority: Any = None,
        priceops_repository: Any = None,
        job_queue: Any = None,
    ) -> None:
        self.repository = repository or InMemoryInterventionRepository()
        self.audit_log = audit_log or InMemoryAuditLog()
        self.label_hooks: list[LabelRegistryHook] = list(label_hooks or ())
        self.policy_version = policy_version
        self.campaign_budget_authority = campaign_budget_authority
        self.priceops_repository = priceops_repository
        self.job_queue = job_queue
        self._lifecycle_transition: ContextVar[_VerifiedLifecycleTransition | None] = ContextVar(
            "intervention_lifecycle_transition", default=None
        )
        self._verified_command_context: ContextVar[tuple[str, str] | None] = ContextVar(
            "intervention_verified_command", default=None
        )

    @contextmanager
    def verified_command_context(self, *, tenant_id: str, actor_subject_id: str):
        token = self._verified_command_context.set((tenant_id, actor_subject_id))
        try:
            yield
        finally:
            self._verified_command_context.reset(token)

    @contextmanager
    def priceops_source_context(self, intervention_id: str, *, audit_delivery: bool = True):
        """Hold the original source before taking native row locks.

        Routers enter this before command_target(lock=True); collectors and
        evaluators use it too, including the observation worker. The initial
        native read selects a lock only; the binding is reread under that lock.
        """
        initial = self._require(intervention_id)
        binding = self._action_binding(initial)
        if (initial.kind is not InterventionKind.PRICE_CHANGE
                or not binding.get("handoff_id")):
            yield
            return
        engine = getattr(getattr(self.repository, "_store", None), "engine", None)
        if engine is None:
            yield  # Explicit in-memory domain fixtures are not SQL authority.
            return
        from shared.infrastructure.persistence.audit_log import DurableAuditLog
        from shared.infrastructure.persistence.repositories import (
            DurableLabelRegistry,
            DurablePriceOpsRepository,
        )

        if (not isinstance(self.audit_log, DurableAuditLog) or self.audit_log._engine is not engine
                or any(not isinstance(hook, DurableLabelRegistry) or hook._store.engine is not engine
                    for hook in self.label_hooks)):
            raise InterventionError("priceops same-engine native audit and label owners required")
        source = self.priceops_repository
        if not isinstance(source, DurablePriceOpsRepository):
            raise InterventionError("priceops canonical source owner required")
        if source._store.engine is not engine:
            raise InterventionError("priceops same-engine source owner required")
        plan_id = binding.get("action_ref")
        if not isinstance(plan_id, str) or not plan_id:
            raise InterventionError("priceops outcome source binding changed")
        with source.source_transaction(plan_id), ExitStack() as stack:
            current = self._require(intervention_id, for_update=True)
            if (current.intervention_id != initial.intervention_id
                    or current.store_id != initial.store_id or current.kind != initial.kind
                    or self._action_binding(current) != binding):
                raise InterventionError("priceops outcome source binding changed")
            sink = self.audit_log._worm_sink
            if sink is not None and audit_delivery:
                from shared.audit.durable_delivery import DurableAuditDelivery
                if getattr(self.job_queue, "_engine", None) is not engine:
                    raise InterventionError("priceops same-engine audit delivery queue required")
                tenant = self._resolve_bound_tenant(current)
                if not tenant:
                    raise InterventionError("priceops audit delivery tenant required")
                stack.enter_context(self.audit_log.transactional_worm_sink(
                    DurableAuditDelivery(engine, tenant, self.job_queue, sink)))
            yield

    @contextmanager
    def verified_lifecycle_transition(self, transition: _VerifiedLifecycleTransition):
        verified = self._verified_command_context.get()
        engine = getattr(getattr(self.repository, "_store", None), "engine", None)
        if (verified != (transition.tenant_id, transition.actor_subject_id)
                or engine is not transition.engine or engine is None):
            raise InterventionError("stale update: lifecycle transaction binding changed")
        if transition.command == "evaluate":
            from shared.infrastructure.persistence.repositories import DurableLabelRegistry
            if not self.label_hooks or any(not isinstance(hook, DurableLabelRegistry)
                    or getattr(getattr(hook, "_store", None), "engine", None) is not engine
                    for hook in self.label_hooks):
                raise InterventionError("lifecycle evaluation requires same-engine durable label hooks")
        token = self._lifecycle_transition.set(transition)
        try:
            yield
            transition.require_complete()
        finally:
            self._lifecycle_transition.reset(token)

    def _save_lifecycle(self, intervention: Intervention) -> Intervention:
        transition = self._lifecycle_transition.get()
        if transition is None:
            return self.repository.save(intervention)
        if intervention.intervention_id == transition.original.intervention_id:
            if transition.saved is not None:
                raise InterventionError("stale update: duplicate lifecycle target save")
            result = self.repository.save_transition(intervention, transition=transition)
            transition.saved = result
            return result
        transition.validate_linked(intervention)
        result = self.repository.create_if_absent(intervention)
        transition.linked.append(result)
        return result

    def register_label_hook(self, hook: LabelRegistryHook) -> None:
        self.label_hooks.append(hook)

    # -- creation ---------------------------------------------------------

    def open_case(
        self,
        *,
        store_id: str,
        kind: InterventionKind | str,
        trigger_ref: str,
        expected_outcome: str,
        planned_start: datetime,
        planned_end: datetime,
        created_by: str,
        window_spec: ObservationWindowSpec | None = None,
        action_spec: dict[str, Any] | None = None,
        correlation_id: str = "",
        intervention_id: str | None = None,
        source_spec: dict[str, Any] | None = None,
    ) -> Intervention:
        """Open a candidate case.

        ``source_spec`` is the identity built by ``open_case_from_priceops``.
        A caller's ``action_spec`` may not carry those fields: a manual case
        stays unbound and never competes with a real handoff for its plan.
        """
        resolved_kind = InterventionKind(kind)
        self._guard_source_binding(None, action_spec)
        if source_spec is not None:
            action_spec = {**(action_spec or {}), **source_spec}
        self._guard_no_bandit_activation(action_spec)
        if self.campaign_budget_authority is not None:
            action_spec = self.campaign_budget_authority.prepare_action(kind=resolved_kind,
                store_id=store_id, action_spec=action_spec)
        elif any(key in (action_spec or {}) for key in ("campaign_budget_proposal", "campaign_budget_binding")):
            from modules.adlift.domain.campaign import CampaignUnavailable
            raise CampaignUnavailable("CAMPAIGN_CANONICAL_NATIVE_OWNER_REQUIRED")
        intervention = new_intervention(
            store_id=store_id,
            kind=resolved_kind,
            trigger_ref=trigger_ref,
            expected_outcome=expected_outcome,
            planned_start=planned_start,
            planned_end=planned_end,
            created_by=created_by,
            window_spec=window_spec,
            action_spec=action_spec,
            policy_version=self.policy_version,
            intervention_id=intervention_id,
        )
        self._save_lifecycle(intervention)
        self._audit(
            intervention,
            action="create",
            outcome="candidate",
            actor=created_by,
            correlation_id=correlation_id,
            reason=f"intervention candidate {resolved_kind.value}",
        )
        if self.campaign_budget_authority is not None:
            self.campaign_budget_authority.register_case(intervention)
        return intervention

    def open_case_from_priceops(
        self,
        *,
        handoff: Any,
        store_id: str,
        created_by: str,
        planned_start: datetime,
        planned_end: datetime,
        expected_outcome: str,
        tenant_id: str | None = None,
        policy_version: str | None = None,
        dataset_version: str = "",
        source_snapshot_ids: Iterable[str] = (),
        action_version: str = "",
        rollback_plan_id: str | None = None,
        exploration_enabled: bool = False,
        window_spec: ObservationWindowSpec | None = None,
        correlation_id: str = "",
        idempotency_key: str | None = None,
    ) -> Intervention:
        """Consume a PriceOps treatment handoff into the standard approval lifecycle.

        The case always starts at CANDIDATE and must still pass eligibility,
        conflict checks, and separate human approval before execution.
        """
        if exploration_enabled:
            raise InterventionError("bandit exploration activation is prohibited")
        verified = self._verified_command_context.get()
        if verified is not None and tenant_id is not None and tenant_id != verified[0]:
            raise InterventionError("cross-tenant action handoff rejected: tenant mismatch")
        if policy_version is not None and policy_version != self.policy_version:
            raise InterventionError(
                f"version drift detected: policy_version {policy_version!r} != {self.policy_version!r}"
            )

        if isinstance(handoff, dict):
            plan_id = str(handoff.get("plan_id") or "").strip()
            handoff_id = str(handoff.get("handoff_id") or "").strip()
            execution_id = str(handoff.get("execution_id") or "").strip()
            treatments = tuple(handoff.get("treatments") or ())
            label_entry_id = str(handoff.get("label_registry_entry_id") or "").strip()
            handoff_corr = str(handoff.get("correlation_id") or "")
        else:
            plan_id = str(getattr(handoff, "plan_id", "") or "").strip()
            handoff_id = str(getattr(handoff, "handoff_id", "") or "").strip()
            execution_id = str(getattr(handoff, "execution_id", "") or "").strip()
            treatments = tuple(getattr(handoff, "treatments", ()) or ())
            label_entry_id = str(getattr(handoff, "label_registry_entry_id", "") or "").strip()
            handoff_corr = str(getattr(handoff, "correlation_id", "") or "")

        if not plan_id or not execution_id:
            raise InterventionError("priceops handoff requires plan_id and execution_id")

        treatment_stores: set[str] = set()
        for item in treatments:
            item_store = item.get("store_id") if isinstance(item, dict) else getattr(item, "store_id", None)
            if item_store:
                treatment_stores.add(str(item_store))
        if treatment_stores and store_id not in treatment_stores:
            raise InterventionError(
                f"priceops handoff does not target store {store_id}"
            )

        deduped_snapshots = _dedupe_str_tuple(source_snapshot_ids)
        effective_action_version = action_version.strip() or execution_id
        effective_tenant = tenant_id if tenant_id is not None else (verified[0] if verified else None)
        effective_policy = policy_version or self.policy_version
        binding = {
            "source_module": "priceops",
            "action_ref": plan_id,
            "action_version": effective_action_version,
            "execution_id": execution_id,
            "handoff_id": handoff_id,
            "label_registry_entry_id": label_entry_id,
            "tenant_id": effective_tenant,
            "policy_version": effective_policy,
            "dataset_version": dataset_version,
            "source_snapshot_ids": list(deduped_snapshots),
            "idempotency_key": idempotency_key,
            "external_delivery_executed": False,
            "exploration_enabled": False,
        }

        for existing in self.repository.list_by_store(store_id):
            existing_binding = existing.action_spec.get("action_outcome_binding")
            if not isinstance(existing_binding, dict):
                continue
            same_key = (
                idempotency_key is not None
                and existing_binding.get("idempotency_key") == idempotency_key
            )
            same_handoff = (
                existing_binding.get("source_module") == "priceops"
                and existing_binding.get("action_ref") == plan_id
                and existing_binding.get("execution_id") == execution_id
            )
            if not (same_key or same_handoff):
                continue
            comparable_keys = (
                "source_module",
                "action_ref",
                "action_version",
                "execution_id",
                "handoff_id",
                "tenant_id",
                "policy_version",
                "dataset_version",
                "source_snapshot_ids",
            )
            if any(existing_binding.get(k) != binding.get(k) for k in comparable_keys):
                raise InterventionError(
                    "idempotency conflict: priceops handoff differs from existing intervention"
                )
            return existing

        source_spec: dict[str, Any] = {
            "priceops_plan_id": plan_id,
            "priceops_handoff_id": handoff_id,
            "priceops_execution_id": execution_id,
            "label_registry_entry_id": label_entry_id,
            "action_outcome_binding": binding,
        }
        action_spec = {"rollback_plan_id": rollback_plan_id} if rollback_plan_id else None

        return self.open_case(
            store_id=store_id,
            kind=InterventionKind.PRICE_CHANGE,
            trigger_ref=f"priceops:{plan_id}",
            expected_outcome=expected_outcome,
            planned_start=planned_start,
            planned_end=planned_end,
            created_by=created_by,
            window_spec=window_spec,
            action_spec=action_spec,
            source_spec=source_spec,
            correlation_id=correlation_id or handoff_corr,
        )

    # -- assignment -------------------------------------------------------

    def assign_case(
        self,
        intervention_id: str,
        *,
        assignee: str,
        actor: str,
        role: str | None = None,
        expected_version: int | None = None,
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        if intervention.is_terminal:
            raise InterventionError(
                f"cannot assign terminal intervention in status {intervention.status.value}"
            )
        self._check_version(intervention, expected_version)
        now = datetime.now(UTC)
        updated = intervention.with_transition(
            to_status=intervention.status,
            actor=actor,
            action="assign",
            reason=f"assigned to {assignee}" + (f" ({role})" if role else ""),
            correlation_id=correlation_id,
            assigned_to=assignee,
            assigned_at=now,
            assigned_by=actor,
            assignment_role=role,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="assign",
            outcome="assigned",
            actor=actor,
            correlation_id=correlation_id,
            reason=f"assigned to {assignee}",
            extra={
                "assigned_to": assignee,
                "assigned_by": actor,
                "assignment_role": role,
                "version": updated.version,
            },
        )
        return updated

    def unassign_case(
        self,
        intervention_id: str,
        *,
        actor: str,
        expected_version: int | None = None,
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        if intervention.is_terminal:
            raise InterventionError(
                f"cannot unassign terminal intervention in status {intervention.status.value}"
            )
        self._check_version(intervention, expected_version)
        updated = intervention.with_transition(
            to_status=intervention.status,
            actor=actor,
            action="unassign",
            reason="unassigned",
            correlation_id=correlation_id,
            assigned_to=None,
            assigned_at=None,
            assigned_by=None,
            assignment_role=None,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="unassign",
            outcome="unassigned",
            actor=actor,
            correlation_id=correlation_id,
            reason="unassigned",
            extra={
                "version": updated.version,
            },
        )
        return updated

    # -- eligibility ------------------------------------------------------

    def check_eligibility(
        self,
        intervention_id: str,
        *,
        eligible: bool,
        actor: str,
        reasons: Iterable[str] = (),
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(
            intervention,
            {InterventionStatus.CANDIDATE, InterventionStatus.ELIGIBILITY_CHECKING},
            "check eligibility",
        )
        result = EligibilityResult(
            eligible=eligible,
            checked_at=datetime.now(UTC),
            reasons=tuple(reasons),
        )
        target = InterventionStatus.ELIGIBLE if eligible else InterventionStatus.INELIGIBLE
        updated = intervention.with_transition(
            to_status=target,
            actor=actor,
            action="check_eligibility",
            reason="eligible" if eligible else "ineligible",
            correlation_id=correlation_id,
            eligibility=result,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="check_eligibility",
            outcome=target.value.lower(),
            actor=actor,
            correlation_id=correlation_id,
            reason=", ".join(result.reasons),
        )
        return updated

    # -- action candidate -------------------------------------------------

    def propose_action(
        self,
        intervention_id: str,
        *,
        action_spec: dict[str, Any],
        actor: str,
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(intervention, {InterventionStatus.ELIGIBLE}, "propose action")
        self._guard_source_binding(intervention, action_spec)
        self._guard_no_bandit_activation(action_spec)
        merged = {**intervention.action_spec, **action_spec}
        self._guard_no_bandit_activation(merged)
        if self.campaign_budget_authority is not None:
            merged = self.campaign_budget_authority.prepare_action(kind=intervention.kind,
                store_id=intervention.store_id, action_spec=merged, existing=intervention)
        elif any(key in merged for key in ("campaign_budget_proposal", "campaign_budget_binding")):
            from modules.adlift.domain.campaign import CampaignUnavailable
            raise CampaignUnavailable("CAMPAIGN_CANONICAL_NATIVE_OWNER_REQUIRED")
        updated = intervention.with_transition(
            to_status=InterventionStatus.ACTION_PROPOSED,
            actor=actor,
            action="propose_action",
            reason="action candidate built",
            correlation_id=correlation_id,
            action_spec=merged,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="propose_action",
            outcome="action_proposed",
            actor=actor,
            correlation_id=correlation_id,
            reason="action candidate built",
        )
        if self.campaign_budget_authority is not None:
            self.campaign_budget_authority.register_case(updated)
        return updated

    # -- conflict control -------------------------------------------------

    def check_conflict(
        self,
        intervention_id: str,
        *,
        actor: str,
        allow_overlap: bool = False,
        reason: str = "",
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(
            intervention,
            {InterventionStatus.ACTION_PROPOSED, InterventionStatus.CONFLICT_CHECKING},
            "check conflict",
        )
        others = self.repository.list_by_store(intervention.store_id)
        conflicts = detect_conflicts(intervention, others)
        has_conflict = bool(conflicts)
        if has_conflict and allow_overlap and not reason.strip():
            raise InterventionError(
                "overriding an intervention conflict requires a resolution reason"
            )
        result = ConflictResult(
            has_conflict=has_conflict,
            checked_at=datetime.now(UTC),
            conflicting_ids=tuple(c.intervention_id for c in conflicts),
            conflicting_kinds=tuple(c.kind.value for c in conflicts),
            resolved=(not has_conflict) or allow_overlap,
            resolution_reason=reason if has_conflict and allow_overlap else "",
        )
        updated = intervention.with_transition(
            to_status=InterventionStatus.CONFLICT_CHECKING,
            actor=actor,
            action="check_conflict",
            reason="conflict detected" if has_conflict else "no conflict",
            correlation_id=correlation_id,
            conflict=result,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="check_conflict",
            outcome="conflict_detected" if has_conflict else "no_conflict",
            actor=actor,
            correlation_id=correlation_id,
            reason=reason,
            extra={
                "conflicting_ids": list(result.conflicting_ids),
                "resolved": result.resolved,
            },
        )
        return updated

    # -- approval (separated from execution) ------------------------------

    def submit_for_approval(
        self,
        intervention_id: str,
        *,
        actor: str,
        correlation_id: str = "",
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(
            intervention, {InterventionStatus.CONFLICT_CHECKING}, "submit for approval"
        )
        if intervention.conflict is None:
            raise InterventionError("conflict check must run before approval")
        if intervention.conflict.blocks_approval:
            raise InterventionError(
                "an unresolved conflict blocks approval; resolve the overlap first"
            )
        updated = intervention.with_transition(
            to_status=InterventionStatus.PENDING_APPROVAL,
            actor=actor,
            action="submit_for_approval",
            reason="submitted for approval",
            correlation_id=correlation_id,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="submit_for_approval",
            outcome="pending_approval",
            actor=actor,
            correlation_id=correlation_id,
            reason="submitted for approval",
        )
        return updated

    def approve(
        self,
        intervention_id: str,
        *,
        actor: str,
        reason: str,
        correlation_id: str = "",
        expected_version: int | None = None,
    ) -> Intervention:
        return self._decide(
            intervention_id,
            approved=True,
            actor=actor,
            reason=reason,
            correlation_id=correlation_id,
            expected_version=expected_version,
        )

    def reject(
        self,
        intervention_id: str,
        *,
        actor: str,
        reason: str,
        correlation_id: str = "",
        expected_version: int | None = None,
    ) -> Intervention:
        return self._decide(
            intervention_id,
            approved=False,
            actor=actor,
            reason=reason,
            correlation_id=correlation_id,
            expected_version=expected_version,
        )

    def _decide(
        self,
        intervention_id: str,
        *,
        approved: bool,
        actor: str,
        reason: str,
        correlation_id: str,
        expected_version: int | None,
    ) -> Intervention:
        if expected_version is not None:
            command_atomic = getattr(self.repository, "command_atomic", None)
            transaction = command_atomic() if callable(command_atomic) else self._atomic_lineage_write()
        else:
            atomic = getattr(self.repository, "atomic", None)
            transaction = atomic() if callable(atomic) else nullcontext()
        with transaction:
            intervention = self._require(intervention_id, for_update=True)
            self._check_version(intervention, expected_version)
            if expected_version is not None and intervention.intervention_id != intervention_id:
                raise InterventionError("stale update: approval aggregate identity changed")
            if approved and actor == intervention.created_by:
                raise InterventionError("creator cannot approve their own intervention")
            if approved and intervention.conflict is not None and intervention.conflict.blocks_approval:
                raise InterventionError("an unresolved conflict blocks approval")
            self._require_status(
                intervention, {InterventionStatus.PENDING_APPROVAL}, "decide"
            )
            if not reason.strip():
                raise InterventionError(
                    "approval and rejection are high-risk and require a reason"
                )
            if self.campaign_budget_authority is not None:
                self.campaign_budget_authority.before_decision(intervention, approved=approved)
            elif approved and "campaign_budget_binding" in intervention.action_spec:
                from modules.adlift.domain.campaign import CampaignUnavailable
                raise CampaignUnavailable("CAMPAIGN_CANONICAL_NATIVE_OWNER_REQUIRED")
            record = ApprovalRecord(
                approved=approved,
                actor_id=actor,
                decision_reason=reason,
                approved_at=datetime.now(UTC),
                policy_version=self.policy_version,
            )
            target = InterventionStatus.APPROVED if approved else InterventionStatus.REJECTED
            updated = intervention.with_transition(
                to_status=target,
                actor=actor,
                action="approve" if approved else "reject",
                reason=reason,
                correlation_id=correlation_id,
                approval=record,
            )
            if expected_version is not None:
                require_positive_intervention_version(updated.version)
                save_expected = getattr(self.repository, "save_expected", None)
                if not callable(save_expected):
                    raise InterventionError("approval requires exact version compare-and-save")
                save_expected(updated, expected_version=expected_version, expected_status=InterventionStatus.PENDING_APPROVAL)
            else:
                self.repository.save(updated)
            self._audit(
                updated,
                action="approve" if approved else "reject",
                outcome=target.value.lower(),
                actor=actor,
                correlation_id=correlation_id,
                reason=reason,
            )
            if self.campaign_budget_authority is not None:
                self.campaign_budget_authority.after_decision(updated, approved=approved)
            return updated

    # -- execution + observation window -----------------------------------

    def execute(
        self,
        intervention_id: str,
        *,
        executor: str,
        correlation_id: str = "",
        executed_at: datetime | None = None,
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(intervention, {InterventionStatus.APPROVED}, "execute")
        if intervention.approval is None or not intervention.approval.approved:
            raise InterventionError("execution requires a recorded approval")
        if self.campaign_budget_authority is not None:
            self.campaign_budget_authority.before_execute(intervention)
        elif "campaign_budget_binding" in intervention.action_spec:
            from modules.adlift.domain.campaign import CampaignUnavailable
            raise CampaignUnavailable("CAMPAIGN_CANONICAL_NATIVE_OWNER_REQUIRED")
        opened_at = executed_at or datetime.now(UTC)
        execution = ExecutionRecord(
            execution_id=f"intervention-exec-{uuid4()}",
            executor=executor,
            executed_at=opened_at,
            status="EXECUTED",
            correlation_id=correlation_id,
        )
        window = ObservationWindow(
            opened_at=opened_at,
            outcome_window_days=intervention.window_spec.outcome_window_days,
            maturity_buffer_days=intervention.window_spec.maturity_buffer_days,
        )
        executing = intervention.with_transition(
            to_status=InterventionStatus.EXECUTING,
            actor=executor,
            action="execute",
            reason="execution coordinated",
            correlation_id=correlation_id,
            execution=execution,
        )
        observing = executing.with_transition(
            to_status=InterventionStatus.OBSERVING,
            actor=executor,
            action="start_observation",
            reason="observation window opened",
            correlation_id=correlation_id,
            observation_window=window,
        )
        self._save_lifecycle(observing)
        self._audit(
            observing,
            action="execute",
            outcome="observing",
            actor=executor,
            correlation_id=correlation_id,
            reason="execution coordinated",
            extra={
                "execution_id": execution.execution_id,
                "label_maturity_time": window.maturity_time.isoformat(),
            },
        )
        if self.campaign_budget_authority is not None:
            self.campaign_budget_authority.after_execute(observing)
        return observing

    # -- outcome collection ----------------------------------------------

    def collect_outcome(
        self,
        intervention_id: str,
        *,
        actor: str,
        incremental_revenue: float,
        incremental_gross_margin: float,
        has_control_group: bool,
        pretrend_status: PretrendStatus | str,
        treatment_store_count: int,
        control_store_count: int,
        evaluation_method: EvaluationMethod | str,
        randomized: bool = False,
        ad_spend: float = 0.0,
        measurement_method: str | None = None,
        correlation_id: str = "",
        action_ref: str = "",
        action_version: str = "",
        source_module: str | None = None,
        tenant_id: str | None = None,
        exposure: ActionExposure | None = None,
        treatment_store_ids: Iterable[str] = (),
        control_store_ids: Iterable[str] = (),
        control_group: ControlGroupSpec | None = None,
        confounders: Iterable[ConfounderEvent] = (),
        source_snapshot_ids: Iterable[str] = (),
        dataset_version: str = "",
        calculation_version: str = CALCULATION_VERSION,
        report_id: str | None = None,
        report_version: int | None = None,
        evidence_assessable: bool = True,
        insufficiency_reason: str | None = None,
        source_outcome_window: tuple[datetime, datetime] | None = None,
        source_label_maturity_time: datetime | None = None,
        source_record_sha256: str = "",
        expected_policy_version: str | None = None,
        expected_action_version: str | None = None,
        expected_dataset_version: str | None = None,
        expected_snapshot_ids: Iterable[str] | None = None,
        idempotency_key: str | None = None,
    ) -> Intervention:
        intervention = self._require(intervention_id)
        if source_outcome_window is not None:
            start, end = source_outcome_window
            if (start.tzinfo is None or end.tzinfo is None or start >= end
                    or (intervention.execution is not None and start < intervention.execution.executed_at)):
                raise InterventionError("invalid source outcome window")
        if source_label_maturity_time is not None:
            if (source_label_maturity_time.tzinfo is None or source_outcome_window is None
                    or source_label_maturity_time < source_outcome_window[1]):
                raise InterventionError("invalid source label maturity time")
        if exposure is not None and exposure.exploration_enabled:
            raise InterventionError("bandit exploration activation is prohibited")

        binding = self._action_binding(intervention)
        bound_tenant = self._resolve_bound_tenant(intervention)
        if tenant_id is not None and bound_tenant is not None and tenant_id != bound_tenant:
            raise InterventionError(
                f"cross-tenant outcome rejected: expected tenant {bound_tenant!r}, got {tenant_id!r}"
            )
        resolved_tenant = tenant_id if tenant_id is not None else bound_tenant
        if exposure is not None and exposure.tenant_id is not None:
            if resolved_tenant is not None and exposure.tenant_id != resolved_tenant:
                raise InterventionError(
                    f"cross-tenant exposure rejected: expected {resolved_tenant!r}, got {exposure.tenant_id!r}"
                )
            if resolved_tenant is None:
                resolved_tenant = exposure.tenant_id

        bound_policy = str(binding.get("policy_version") or intervention.policy_version)
        if expected_policy_version is not None and expected_policy_version != bound_policy:
            raise InterventionError(
                f"version drift detected: policy_version {expected_policy_version!r} != {bound_policy!r}"
            )

        bound_action_ref = str(
            binding.get("action_ref")
            or intervention.action_spec.get("campaign_budget_binding", {}).get("campaign_id")
            or ""
        )
        resolved_action_ref = action_ref or (exposure.action_ref if exposure else "") or bound_action_ref
        if bound_action_ref and action_ref and action_ref != bound_action_ref:
            raise InterventionError(
                f"version drift detected: action_ref {action_ref!r} != bound {bound_action_ref!r}"
            )

        bound_action_version = str(binding.get("action_version") or "")
        resolved_action_version = action_version or (exposure.action_version if exposure else "") or bound_action_version
        if bound_action_version and action_version and action_version != bound_action_version:
            raise InterventionError(
                f"version drift detected: action_version {action_version!r} != bound {bound_action_version!r}"
            )
        if expected_action_version is not None and resolved_action_version != expected_action_version:
            raise InterventionError(
                f"version drift detected: action_version {resolved_action_version!r} != expected {expected_action_version!r}"
            )

        bound_dataset_version = str(
            binding.get("dataset_version")
            or intervention.action_spec.get("campaign_budget_binding", {}).get("declared_data_version")
            or ""
        )
        resolved_dataset_version = (
            dataset_version
            or (exposure.dataset_version if exposure else "")
            or bound_dataset_version
        )
        if bound_dataset_version and dataset_version and dataset_version != bound_dataset_version:
            raise InterventionError(
                f"version drift detected: dataset_version {dataset_version!r} != bound {bound_dataset_version!r}"
            )
        if expected_dataset_version is not None and resolved_dataset_version != expected_dataset_version:
            raise InterventionError(
                f"version drift detected: dataset_version {resolved_dataset_version!r} != expected {expected_dataset_version!r}"
            )

        resolved_snapshots = _dedupe_str_tuple(
            (
                *(binding.get("source_snapshot_ids") or ()),
                *(exposure.source_snapshot_ids if exposure else ()),
                *source_snapshot_ids,
            )
        )
        if expected_snapshot_ids is not None:
            expected_snap_set = set(_dedupe_str_tuple(expected_snapshot_ids))
            if set(resolved_snapshots) != expected_snap_set:
                raise InterventionError(
                    "version drift detected: source_snapshot_ids mismatch"
                )

        resolved_source_module = (
            source_module
            or (exposure.source_module if exposure else "")
            or str(binding.get("source_module") or "")
            # An operator's own measurement is not a PriceOps/AdLift record
            # merely because of the treatment kind.
            or "intervention"
        )
        resolved_treatment_stores = _dedupe_str_tuple(
            (
                *(exposure.treatment_store_ids if exposure else ()),
                *treatment_store_ids,
            )
        )
        if not resolved_treatment_stores:
            resolved_treatment_stores = (intervention.store_id,)
        resolved_control_stores = _dedupe_str_tuple(
            (
                *(control_group.control_store_ids if control_group else ()),
                *control_store_ids,
            )
        )
        resolved_confounders = _merge_confounders(confounders)

        source_owner = self._outcome_source_owner(intervention)
        if source_owner is not None and (not source_record_sha256 or source_module != source_owner):
            raise InterventionError(f"source-bound outcome is collected only from its {source_owner} record")

        candidate_outcome = InterventionOutcome(
            collected_at=datetime.now(UTC),
            incremental_revenue=incremental_revenue,
            incremental_gross_margin=incremental_gross_margin,
            has_control_group=has_control_group,
            pretrend_status=PretrendStatus(pretrend_status),
            treatment_store_count=treatment_store_count,
            control_store_count=control_store_count,
            evaluation_method=EvaluationMethod(evaluation_method),
            randomized=randomized,
            ad_spend=ad_spend,
            measurement_method=measurement_method or "panel_did",
            action_ref=resolved_action_ref,
            action_version=resolved_action_version,
            source_module=resolved_source_module,
            tenant_id=resolved_tenant,
            exposure=exposure,
            treatment_store_ids=resolved_treatment_stores,
            control_store_ids=resolved_control_stores,
            control_group=control_group,
            confounders=resolved_confounders,
            source_snapshot_ids=resolved_snapshots,
            dataset_version=resolved_dataset_version,
            calculation_version=calculation_version,
            report_id=report_id,
            report_version=report_version,
            evidence_assessable=evidence_assessable,
            insufficiency_reason=insufficiency_reason,
            idempotency_key=idempotency_key,
            source_outcome_window=source_outcome_window,
            source_label_maturity_time=source_label_maturity_time,
            source_record_sha256=source_record_sha256,
        )

        if (
            self._lifecycle_transition.get() is None
            and idempotency_key is not None
            and intervention.outcome is not None
            and intervention.outcome.idempotency_key == idempotency_key
        ):
            if self._outcome_fingerprint(intervention.outcome) == self._outcome_fingerprint(candidate_outcome):
                return intervention
            raise InterventionError(
                f"idempotency conflict: outcome payload differs for key {idempotency_key!r}"
            )

        self._require_status(intervention, {InterventionStatus.OBSERVING}, "collect outcome")
        if source_owner is not None and intervention.outcome is not None:
            raise InterventionError("source-bound outcome is already collected and cannot be replaced")
        if source_owner == "priceops" and self.priceops_repository is not None:
            # This is the only slot. Apply the check evaluation will apply
            # before filling it, so it can never hold a result no one can use.
            self._require_priceops_source(replace(intervention, outcome=candidate_outcome))
        updated = intervention.with_transition(
            to_status=InterventionStatus.OBSERVING,
            actor=actor,
            action="collect_outcome",
            reason="outcome collected",
            correlation_id=correlation_id,
            outcome=candidate_outcome,
        )
        self._save_lifecycle(updated)
        audit_extra: dict[str, Any] = {
            "action_ref": candidate_outcome.action_ref,
            "action_version": candidate_outcome.action_version,
            "source_module": candidate_outcome.source_module,
            "source_snapshot_ids": list(candidate_outcome.source_snapshot_ids),
            "dataset_version": candidate_outcome.dataset_version,
            "calculation_version": candidate_outcome.calculation_version,
            "control_store_ids": list(candidate_outcome.control_store_ids),
            "confounder_ids": [c.event_id for c in candidate_outcome.confounders],
            "confounder_kinds": [c.kind for c in candidate_outcome.confounders],
            "report_id": candidate_outcome.report_id,
            "report_version": candidate_outcome.report_version,
            "idempotency_key": candidate_outcome.idempotency_key,
            "source_outcome_window": candidate_outcome.to_dict()["source_outcome_window"],
            "source_label_maturity_time": candidate_outcome.to_dict()["source_label_maturity_time"],
            "source_record_sha256": candidate_outcome.source_record_sha256,
        }
        if resolved_tenant is not None:
            audit_extra["tenant_id"] = resolved_tenant
        self._audit(
            updated,
            action="collect_outcome",
            outcome="outcome_collected",
            actor=actor,
            correlation_id=correlation_id,
            reason="outcome collected",
            extra=audit_extra,
        )
        return updated

    @staticmethod
    def _require_adlift_store_report(intervention: Intervention, report: Any) -> Any:
        """Select persisted store actuals, including on completed replays.

        A missing legacy row needs recomputation from the source panel; neither
        campaign totals nor an equal split are attributable store actuals.
        """
        if intervention.kind is not InterventionKind.AD_CAMPAIGN:
            raise InterventionError(
                f"adlift outcome requires AD_CAMPAIGN intervention, got {intervention.kind.value}"
            )
        if intervention.store_id not in tuple(report.treatment_store_ids):
            raise InterventionError(
                f"adlift report {report.campaign_id} does not include store {intervention.store_id}"
            )
        results = getattr(report, "store_results", ())
        if (tuple(result.store_id for result in results) != tuple(report.treatment_store_ids)
                or len({result.store_id for result in results}) != len(results)):
            raise InterventionError("AdLift store-level results required: missing or duplicate store actuals")
        result = next(result for result in results if result.store_id == intervention.store_id)
        expected_controls = tuple(match.control_store_id for match in report.matched_controls
            if match.treatment_store_id == intervention.store_id)
        if (result.control_store_ids != expected_controls
                or not set(expected_controls) <= set(report.control_store_ids)):
            raise InterventionError("AdLift store-level results do not match the original controls")
        return result

    def collect_adlift_outcome(self, intervention_id: str, *, report: Any, actor: str, **kwargs: Any) -> Intervention:
        """Direct collection and service writeback share the canonical boundary."""
        authority = self.campaign_budget_authority
        if authority is None:
            if "campaign_budget_binding" in self._require(intervention_id).action_spec:
                raise InterventionError("canonical campaign authority required for bound case")
            return self._collect_adlift_outcome(intervention_id, report=report, actor=actor, **kwargs)
        from modules.adlift.domain.campaign import (
            CampaignConflict,
            CampaignForbidden,
            CampaignNotFound,
            CampaignUnavailable,
        )
        try:
            with authority.outcome_write_context(self, intervention_id, tenant_id=kwargs.get("tenant_id")):
                actual, version = authority.report_for_intervention(self._require(intervention_id),
                    tenant_id=kwargs.get("tenant_id"), report=report)
                if kwargs.get("dataset_version") and kwargs["dataset_version"] != version:
                    raise InterventionError("version drift detected: dataset_version differs from campaign")
                kwargs["dataset_version"] = version
                return self._collect_adlift_outcome(intervention_id, report=actual, actor=actor, **kwargs)
        except (CampaignConflict, CampaignForbidden, CampaignNotFound, CampaignUnavailable) as exc:
            raise InterventionError(str(exc)) from exc

    def _collect_adlift_outcome(
        self,
        intervention_id: str,
        *,
        report: Any,
        actor: str,
        dataset_version: str = "",
        action_version: str | None = None,
        extra_confounders: Iterable[ConfounderEvent] = (),
        expected_policy_version: str | None = None,
        expected_action_version: str | None = None,
        expected_dataset_version: str | None = None,
        expected_snapshot_ids: Iterable[str] | None = None,
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> Intervention:
        """Consume an AdLift IncrementalityReport into InterventionOutcome."""
        intervention = self._require(intervention_id)
        store_result = self._require_adlift_store_report(intervention, report)
        budget_binding = intervention.action_spec.get("campaign_budget_binding")
        action_binding = self._action_binding(intervention)
        bound_campaign_id = (
            (budget_binding.get("campaign_id") if isinstance(budget_binding, dict) else None)
            or action_binding.get("action_ref")
        )
        if bound_campaign_id and report.campaign_id != bound_campaign_id:
            raise InterventionError(
                f"version drift detected: campaign_id {report.campaign_id!r} != bound {bound_campaign_id!r}"
            )

        # A pooled pretrend can hide opposing store trends. Preserve any
        # campaign-level failure and never upgrade a store's failed pretrend.
        pretrend_raw = str(report.pre_trend_status)
        if pretrend_raw == "PASS":
            pretrend_raw = str(store_result.pre_trend_status)
        mapped_pretrend = (
            PretrendStatus.PASS
            if pretrend_raw == "PASS"
            else PretrendStatus.FAIL
            if pretrend_raw == "FAIL"
            else PretrendStatus.INCONCLUSIVE
        )
        control_ids = _dedupe_str_tuple(store_result.control_store_ids)
        has_control_group = bool(control_ids)
        matched_pairs = tuple(
            (str(m.treatment_store_id), str(m.control_store_id))
            for m in getattr(report, "matched_controls", ())
            if m.treatment_store_id == intervention.store_id
        )
        control_group = (
            ControlGroupSpec(
                control_store_ids=control_ids,
                matched_pairs=matched_pairs,
                matching_method="nearest_pre_average" if matched_pairs else "",
                pretrend_status=mapped_pretrend,
            )
            if has_control_group
            else None
        )

        window = intervention.observation_window
        conf_start = window.opened_at if window else intervention.planned_start
        conf_end = window.outcome_window_end if window else intervention.planned_end
        contamination_confounders = tuple(
            ConfounderEvent(
                event_id=f"adlift-contamination:{report.report_id}:{finding.store_id}:{index}",
                kind="contamination",
                store_id=str(finding.store_id),
                started_at=conf_start,
                ended_at=conf_end,
                severity="blocking",
                source_ref=",".join(str(x) for x in finding.intervention_ids),
                description=f"AdLift {finding.role} store contamination",
            )
            for index, finding in enumerate(getattr(report, "contamination", ()))
        )

        resolved_snapshots = _dedupe_str_tuple(store_result.source_snapshot_ids)
        resolved_action_version = action_version or f"report-v{report.report_version}"
        bound_tenant = self._resolve_bound_tenant(intervention)
        effective_tenant = tenant_id if tenant_id is not None else bound_tenant
        exposure = ActionExposure(
            source_module="adlift",
            action_ref=str(report.campaign_id),
            action_version=resolved_action_version,
            execution_id=(
                intervention.execution.execution_id if intervention.execution else ""
            ),
            tenant_id=effective_tenant,
            treatment_store_ids=(intervention.store_id,),
            exposure_start=conf_start,
            exposure_end=conf_end,
            exposed_units=1,
            ad_spend=float(store_result.ad_spend),
            dataset_version=dataset_version,
            source_snapshot_ids=resolved_snapshots,
            external_delivery_executed=False,
            exploration_enabled=False,
        )
        calc_version = (
            f"{CALCULATION_VERSION}|adlift:"
            f"{report.model_version}:{report.feature_version}:{report.policy_version}"
        )
        insufficiency = store_result.insufficiency_reason or getattr(report, "insufficiency_reason", None)
        insufficiency_code = (
            insufficiency.value
            if hasattr(insufficiency, "value")
            else str(insufficiency)
            if insufficiency is not None
            else None
        )
        eval_method = (
            EvaluationMethod.DID
            if has_control_group
            else EvaluationMethod.BEFORE_AFTER
        )
        return self.collect_outcome(
            intervention_id,
            actor=actor,
            incremental_revenue=float(store_result.incremental_revenue),
            incremental_gross_margin=float(store_result.incremental_gross_margin),
            has_control_group=has_control_group,
            pretrend_status=mapped_pretrend,
            treatment_store_count=1,
            control_store_count=len(control_ids),
            evaluation_method=eval_method,
            randomized=False,
            ad_spend=float(store_result.ad_spend),
            measurement_method=str(report.measurement_method),
            correlation_id=correlation_id,
            action_ref=str(report.campaign_id),
            action_version=resolved_action_version,
            source_module="adlift",
            tenant_id=effective_tenant,
            exposure=exposure,
            treatment_store_ids=(intervention.store_id,),
            control_store_ids=control_ids,
            control_group=control_group,
            confounders=_merge_confounders(contamination_confounders, extra_confounders),
            source_snapshot_ids=resolved_snapshots,
            dataset_version=dataset_version,
            calculation_version=calc_version,
            report_id=str(report.report_id),
            report_version=int(report.report_version),
            source_outcome_window=(
                report.observed_window if self.campaign_budget_authority is not None else None
            ),
            source_record_sha256=self._source_record_digest(report),
            evidence_assessable=store_result.evidence_assessable and bool(getattr(report, "evidence_assessable", True)),
            insufficiency_reason=insufficiency_code,
            expected_policy_version=expected_policy_version,
            expected_action_version=expected_action_version,
            expected_dataset_version=expected_dataset_version,
            expected_snapshot_ids=expected_snapshot_ids,
            idempotency_key=idempotency_key,
        )

    def _require_priceops_source(self, intervention: Intervention, evaluation: Any = None) -> datetime | None:
        """Verify the original PriceOps owner and return its label deadline.

        With no supplied evaluation, recheck the collected source projection.
        Unbound in-memory domain fixtures retain their explicit-input contract;
        durable handoffs must resolve the original same-engine business records.
        Callers hold priceops_source_context through native, label and audit saves.
        """
        binding = self._action_binding(intervention)
        native_engine = getattr(getattr(self.repository, "_store", None), "engine", None)
        explicit_deadline = getattr(evaluation, "label_maturity_time", None)
        if not binding.get("handoff_id") and self.priceops_repository is None:
            return explicit_deadline
        source = self.priceops_repository
        if source is None:
            if native_engine is None:
                return explicit_deadline
            raise InterventionError("priceops canonical source owner required")
        if native_engine is not None and getattr(getattr(source, "_store", None), "engine", None) is not native_engine:
            raise InterventionError("priceops same-engine source owner required")
        recheck_outcome = evaluation is None
        if recheck_outcome:
            evaluation = source.get_evaluation(binding.get("action_ref"))
            if evaluation is None:
                raise InterventionError("priceops persisted source evaluation required")
        persisted = source.get_evaluation(evaluation.plan_id)
        if persisted is None or persisted != evaluation:
            raise InterventionError("priceops evaluation differs from persisted source actuals")
        plan = source.get_plan(evaluation.plan_id)
        execution = source.get_execution(evaluation.plan_id)
        handoffs = source.list_handoffs(evaluation.plan_id)
        # Read every entry of this plan: a duplicate or a foreign identity is
        # not narrowed away into a seemingly valid label.
        labels = source.list_label_entries(evaluation.plan_id)
        snapshots = list(dict.fromkeys(snapshot for item in plan.items if item.store_id == intervention.store_id
            for snapshot in item.source_snapshot_ids)) if plan is not None else []
        tenant = self._resolve_bound_tenant(intervention)
        from modules.intervention.application.approval_contract import verified_creator_subject

        if (plan is None or execution is None or len(handoffs) != 1
                or plan.tenant_id != tenant
                or intervention.store_id not in {item.store_id for item in plan.items}
                or intervention.store_id not in {item.store_id for item in execution.treatments}
                or handoffs[0].execution_id != execution.execution_id
                or handoffs[0].treatments != execution.treatments
                or binding.get("source_module") != "priceops"
                or binding.get("action_ref") != plan.plan_id
                or binding.get("policy_version") != intervention.policy_version
                or binding.get("tenant_id") != plan.tenant_id
                or binding.get("execution_id") != execution.execution_id
                or binding.get("action_version") != execution.execution_id
                or binding.get("handoff_id") != handoffs[0].handoff_id
                or len(labels) != 1
                or labels[0].plan_id != plan.plan_id
                or labels[0].execution_id != execution.execution_id
                or labels[0].entry_id != handoffs[0].label_registry_entry_id
                or binding.get("label_registry_entry_id") != labels[0].entry_id
                or not snapshots or binding.get("source_snapshot_ids") != snapshots
                or binding.get("exploration_enabled") is not False
                or (native_engine is not None and verified_creator_subject(intervention,
                    tenant_id=plan.tenant_id, audit_log=self.audit_log) != execution.executor)):
            raise InterventionError("priceops outcome source binding changed")
        observed_until = evaluation.outcome_window[1]
        if (observed_until.tzinfo is None or evaluation.generated_at.tzinfo is None
                or observed_until > evaluation.generated_at or observed_until > datetime.now(UTC)):
            # The case holds one outcome; days not yet observed must not fill it.
            raise InterventionError("priceops source evaluation precedes the end of its outcome window")
        if execution.executed_at.tzinfo is None or evaluation.outcome_window[0] < execution.executed_at:
            # Days before the new price took effect are not its outcome.
            raise InterventionError("priceops source outcome window starts before the price execution")
        # The evaluated window may close before the label the activation promised.
        deadline = max(evaluation.label_maturity_time, labels[0].label_maturity_time)
        if recheck_outcome:
            outcome = intervention.outcome
            actuals = self._priceops_store_actuals(evaluation, intervention.store_id)
            margin = actuals.actual_incremental_gross_margin if actuals is not None else evaluation.actual_incremental_gross_margin
            if (outcome is None or outcome.source_module != "priceops"
                    or outcome.action_ref != evaluation.plan_id
                    or outcome.action_version != binding.get("action_version")
                    or outcome.report_id != evaluation.evaluation_id
                    or not outcome.source_record_sha256
                    or outcome.source_record_sha256 != self._source_record_digest(evaluation)
                    or outcome.source_outcome_window != evaluation.outcome_window
                    or outcome.source_label_maturity_time != deadline
                    or outcome.measurement_method != evaluation.measurement_method
                    or outcome.calculation_version != f"{CALCULATION_VERSION}|priceops:{evaluation.measurement_method}"
                    or outcome.incremental_gross_margin != margin
                    or (actuals is not None and (
                        outcome.incremental_revenue != actuals.incremental_revenue
                        or not set(actuals.source_snapshot_ids) <= set(outcome.source_snapshot_ids)))):
                raise InterventionError("priceops collected outcome differs from current source actuals")
        return deadline

    @staticmethod
    def _source_record_digest(record: Any) -> str:
        """Bind the full original source, including metadata and row presence."""
        try:
            encoded = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InterventionError("outcome source record is not canonical JSON") from exc
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _priceops_store_actuals(evaluation: Any, store_id: str) -> Any:
        """One source-row validation for both collection and later evaluation."""
        rows = getattr(evaluation, "store_results", ())
        source_store_ids = getattr(evaluation, "store_ids", ())
        if not rows and not source_store_ids:
            return None  # Legacy explicit-revenue domain contract.
        from modules.priceops.domain.pricing import StorePricingActuals

        if (not isinstance(rows, tuple) or not isinstance(source_store_ids, tuple)
                or not source_store_ids
                or any(not isinstance(s, str) or not s.strip() for s in source_store_ids)
                or len(set(source_store_ids)) != len(source_store_ids)
                or any(not isinstance(row, StorePricingActuals) or not isinstance(row.store_id, str)
                    or not row.store_id.strip() for row in rows)
                or len({row.store_id for row in rows}) != len(rows)
                or {row.store_id for row in rows} != set(source_store_ids)):
            raise InterventionError("priceops store actuals set invalid")
        matching = [row for row in rows if row.store_id == store_id]
        if len(matching) != 1:
            raise InterventionError("priceops store actuals required")
        actuals = matching[0]
        if (type(actuals.incremental_revenue) not in (int, float)
                or type(actuals.actual_incremental_gross_margin) not in (int, float)
                or not isfinite(actuals.incremental_revenue)
                or not isfinite(actuals.actual_incremental_gross_margin)
                or not isinstance(actuals.source_snapshot_ids, tuple)
                or not actuals.source_snapshot_ids
                or any(not isinstance(s, str) or not s.strip() for s in actuals.source_snapshot_ids)):
            raise InterventionError("priceops observed store actuals invalid")
        return actuals

    @_locked_outcome_evaluation
    def collect_priceops_outcome(
        self,
        intervention_id: str,
        *,
        evaluation: Any,
        actor: str,
        incremental_revenue: float | None = None,
        has_control_group: bool = False,
        pretrend_status: PretrendStatus | str = PretrendStatus.INCONCLUSIVE,
        treatment_store_ids: Iterable[str] = (),
        control_store_ids: Iterable[str] = (),
        control_group: ControlGroupSpec | None = None,
        confounders: Iterable[ConfounderEvent] = (),
        source_snapshot_ids: Iterable[str] = (),
        dataset_version: str = "",
        action_version: str | None = None,
        tenant_id: str | None = None,
        randomized: bool = False,
        expected_policy_version: str | None = None,
        expected_action_version: str | None = None,
        expected_dataset_version: str | None = None,
        expected_snapshot_ids: Iterable[str] | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> Intervention:
        """Consume a PriceOps PricingEffectEvaluation into InterventionOutcome."""
        intervention = self._require(intervention_id)
        if intervention.kind is not InterventionKind.PRICE_CHANGE:
            raise InterventionError(
                f"priceops outcome requires PRICE_CHANGE intervention, got {intervention.kind.value}"
            )
        plan_id = str(getattr(evaluation, "plan_id", "") or "").strip()
        if not plan_id:
            raise InterventionError("priceops evaluation requires plan_id")
        action_binding = self._action_binding(intervention)
        bound_plan_id = str(
            action_binding.get("action_ref")
            or intervention.action_spec.get("priceops_plan_id")
            or ""
        )
        if bound_plan_id and plan_id != bound_plan_id:
            raise InterventionError(
                f"version drift detected: plan_id {plan_id!r} != bound {bound_plan_id!r}"
            )

        resolved_treatment = _dedupe_str_tuple(treatment_store_ids) or (intervention.store_id,)
        if resolved_treatment != (intervention.store_id,):
            raise InterventionError("priceops outcome requires the native store's actuals, not aggregate treatment")
        store_actuals = self._priceops_store_actuals(evaluation, intervention.store_id)
        if store_actuals is not None:
            if incremental_revenue is not None and incremental_revenue != store_actuals.incremental_revenue:
                raise InterventionError("priceops observed revenue differs from source evaluation")
            incremental_revenue = store_actuals.incremental_revenue
            source_snapshot_ids = (*source_snapshot_ids, *store_actuals.source_snapshot_ids)
        resolved_control = _dedupe_str_tuple(
            (
                *(control_group.control_store_ids if control_group else ()),
                *control_store_ids,
            )
        )
        resolved_pretrend = PretrendStatus(pretrend_status)
        effective_control_group = control_group
        if effective_control_group is None and has_control_group and resolved_control:
            effective_control_group = ControlGroupSpec(
                control_store_ids=resolved_control,
                matching_method="matched_cohort",
                pretrend_status=resolved_pretrend,
            )

        if incremental_revenue is None:
            raise InterventionError("priceops outcome requires observed incremental revenue; gross margin is not revenue")
        method_raw = str(getattr(evaluation, "measurement_method", None) or "").strip()
        if not method_raw or method_raw != evaluation.measurement_method:
            raise InterventionError("priceops source evaluation requires a measurement method")
        label_deadline = self._require_priceops_source(intervention, evaluation)
        exp_start, exp_end = evaluation.outcome_window
        resolved_action_version = (
            action_version
            or str(action_binding.get("action_version") or "")
            or str(getattr(evaluation, "evaluation_id", "") or plan_id)
        )
        resolved_dataset_version = dataset_version or str(action_binding.get("dataset_version") or "")
        resolved_snapshots = _dedupe_str_tuple(
            (*(action_binding.get("source_snapshot_ids") or ()), *source_snapshot_ids)
        )
        bound_tenant = self._resolve_bound_tenant(intervention)
        effective_tenant = tenant_id if tenant_id is not None else bound_tenant
        exposure = ActionExposure(
            source_module="priceops",
            action_ref=plan_id,
            action_version=resolved_action_version,
            execution_id=(
                intervention.execution.execution_id if intervention.execution else ""
            ),
            tenant_id=effective_tenant,
            treatment_store_ids=resolved_treatment,
            exposure_start=exp_start,
            exposure_end=exp_end,
            exposed_units=len(resolved_treatment),
            ad_spend=0.0,
            dataset_version=resolved_dataset_version,
            source_snapshot_ids=resolved_snapshots,
            external_delivery_executed=False,
            exploration_enabled=False,
        )
        actual_gm = float(store_actuals.actual_incremental_gross_margin
            if store_actuals is not None else evaluation.actual_incremental_gross_margin)
        resolved_rev = float(incremental_revenue)
        eval_method = (
            EvaluationMethod.DID
            if has_control_group and "did" in method_raw.lower()
            else EvaluationMethod.MATCHED_BEFORE_AFTER
            if has_control_group
            else EvaluationMethod.BEFORE_AFTER
        )
        calc_version = f"{CALCULATION_VERSION}|priceops:{method_raw}"
        return self.collect_outcome(
            intervention_id,
            actor=actor,
            incremental_revenue=resolved_rev,
            incremental_gross_margin=actual_gm,
            has_control_group=has_control_group,
            pretrend_status=resolved_pretrend,
            treatment_store_count=len(resolved_treatment),
            control_store_count=len(resolved_control),
            evaluation_method=eval_method,
            randomized=randomized,
            ad_spend=0.0,
            measurement_method=method_raw,
            correlation_id=correlation_id,
            action_ref=plan_id,
            action_version=resolved_action_version,
            source_module="priceops",
            tenant_id=effective_tenant,
            exposure=exposure,
            treatment_store_ids=resolved_treatment,
            control_store_ids=resolved_control,
            control_group=effective_control_group,
            confounders=confounders,
            source_snapshot_ids=resolved_snapshots,
            dataset_version=resolved_dataset_version,
            calculation_version=calc_version,
            report_id=str(getattr(evaluation, "evaluation_id", "") or "") or None,
            source_outcome_window=evaluation.outcome_window,
            source_label_maturity_time=label_deadline,
            source_record_sha256=self._source_record_digest(evaluation),
            evidence_assessable=True,
            expected_policy_version=expected_policy_version,
            expected_action_version=expected_action_version,
            expected_dataset_version=expected_dataset_version,
            expected_snapshot_ids=expected_snapshot_ids,
            idempotency_key=idempotency_key,
        )

    # -- effect evaluation + label writeback ------------------------------

    @staticmethod
    def evaluation_time(now: datetime | None) -> datetime:
        """An as-of time may look back, never past the server clock.

        Maturity is a fact about elapsed time, so a caller's future ``now``
        cannot settle a window that is still open.
        """
        server_now = datetime.now(UTC)
        if now is None:
            return server_now
        if now.tzinfo is None:
            raise InterventionError("evaluation time requires a timezone")
        if now > server_now:
            raise InterventionError("evaluation time is later than the server clock")
        return now

    @_locked_outcome_evaluation
    def evaluate_effect(
        self,
        intervention_id: str,
        *,
        actor: str,
        now: datetime | None = None,
        replicated: bool = False,
        correlation_id: str = "",
        tenant_id: str | None = None,
        extra_confounders: Iterable[ConfounderEvent] = (),
        expected_policy_version: str | None = None,
        expected_action_version: str | None = None,
        expected_dataset_version: str | None = None,
        expected_calculation_version: str | None = None,
    ) -> EffectEvaluationOutcome:
        intervention = self._require(intervention_id)
        # Also allow EVALUATING so that an immature-evaluate can be retried once
        # the observation window has settled.  When evaluate_effect is first called
        # with an immature window the case stays in EVALUATING (not COMPLETED).  The
        # operator must be able to call evaluate_effect again later — this is the
        # canonical "mature retry" path described in ODP-MOD-05 §7.
        self._require_status(
            intervention,
            {InterventionStatus.OBSERVING, InterventionStatus.EVALUATING},
            "evaluate effect",
        )
        if intervention.outcome is None:
            raise InterventionError("cannot evaluate effect before an outcome is collected")
        if intervention.observation_window is None:
            raise InterventionError("cannot evaluate effect without an observation window")

        outcome = intervention.outcome
        window = intervention.observation_window
        binding = self._action_binding(intervention)
        bound_tenant = self._resolve_bound_tenant(intervention)
        if tenant_id is not None and bound_tenant is not None and tenant_id != bound_tenant:
            raise InterventionError(
                f"cross-tenant evaluation rejected: expected {bound_tenant!r}, got {tenant_id!r}"
            )
        if outcome.tenant_id is not None and bound_tenant is not None and outcome.tenant_id != bound_tenant:
            raise InterventionError(
                f"cross-tenant evaluation rejected: outcome tenant {outcome.tenant_id!r} != {bound_tenant!r}"
            )
        if tenant_id is not None and outcome.tenant_id is not None and outcome.tenant_id != tenant_id:
            raise InterventionError(
                f"cross-tenant evaluation rejected: expected {tenant_id!r}, got {outcome.tenant_id!r}"
            )
        resolved_tenant = tenant_id if tenant_id is not None else (outcome.tenant_id if outcome.tenant_id is not None else bound_tenant)

        bound_policy = str(binding.get("policy_version") or intervention.policy_version)
        if expected_policy_version is not None and expected_policy_version != bound_policy:
            raise InterventionError(
                f"version drift detected: policy_version {expected_policy_version!r} != {bound_policy!r}"
            )
        if expected_action_version is not None and outcome.action_version != expected_action_version:
            raise InterventionError(
                f"version drift detected: action_version {outcome.action_version!r} != {expected_action_version!r}"
            )
        if expected_dataset_version is not None and outcome.dataset_version != expected_dataset_version:
            raise InterventionError(
                f"version drift detected: dataset_version {outcome.dataset_version!r} != {expected_dataset_version!r}"
            )
        if (
            expected_calculation_version is not None
            and outcome.calculation_version != expected_calculation_version
        ):
            raise InterventionError(
                f"version drift detected: calculation_version {outcome.calculation_version!r} != {expected_calculation_version!r}"
            )

        if "campaign_budget_binding" in intervention.action_spec:
            report, version = self.campaign_budget_authority.report_for_intervention(
                intervention, tenant_id=resolved_tenant)
            row = self._require_adlift_store_report(intervention, report)
            if (outcome.source_module != "adlift"
                    or outcome.action_ref != report.campaign_id
                    or outcome.report_id != report.report_id
                    or outcome.report_version != report.report_version
                    or outcome.dataset_version != version
                    or outcome.calculation_version != f"{CALCULATION_VERSION}|adlift:"
                        f"{report.model_version}:{report.feature_version}:{report.policy_version}"
                    or outcome.source_snapshot_ids != _dedupe_str_tuple(row.source_snapshot_ids)
                    or outcome.incremental_revenue != row.incremental_revenue
                    or outcome.incremental_gross_margin != row.incremental_gross_margin
                    or not outcome.source_record_sha256
                    or outcome.source_record_sha256 != self._source_record_digest(report)):
                raise InterventionError("CAMPAIGN_COLLECTED_OUTCOME_SOURCE_CHANGED")

        # A manual PRICE_CHANGE is not a PriceOps handoff merely because the
        # application has a source repository configured. Preserve that entry's
        # existing operator-outcome contract; source-bound cases fail closed.
        if intervention.kind is InterventionKind.PRICE_CHANGE and (
            self._outcome_source_owner(intervention) == "priceops" or outcome.source_record_sha256
        ):
            self._require_priceops_source(intervention)

        evaluated_at = self.evaluation_time(now)
        outcome_start, outcome_end, maturity_time = outcome.observation_period(window)
        mature = evaluated_at >= maturity_time

        relevant_treatment_stores = outcome.treatment_store_ids or (intervention.store_id,)
        control_ids = _dedupe_str_tuple(
            outcome.control_group.control_store_ids
            if (outcome.control_group and outcome.control_group.control_store_ids)
            else outcome.control_store_ids
        )
        relevant_stores = set(relevant_treatment_stores) | set(control_ids) | {intervention.store_id}

        explicit_confounders = [
            conf
            for conf in _merge_confounders(outcome.confounders, extra_confounders)
            if conf.is_blocking
            and conf.store_id in relevant_stores
            and conf.overlaps(min(window.opened_at, outcome_start), maturity_time)
        ]
        overlap_confounders = self._detect_overlapping_confounders(
            intervention,
            started_at=min(window.opened_at, outcome_start),
            ended_at=max(window.outcome_window_end, outcome_end),
            relevant_stores=relevant_stores,
        )
        active_confounders = _merge_confounders(explicit_confounders, overlap_confounders)

        disqualification_reasons: list[str] = []
        if not mature:
            disqualification_reasons.append("observation_window_not_mature")
        if not outcome.evidence_assessable:
            disqualification_reasons.append(
                f"unassessable:{outcome.insufficiency_reason or 'INSUFFICIENT_EVIDENCE'}"
            )
        disqualification_reasons.extend(outcome.control_disqualification_reasons)
        if outcome.pretrend_status is not PretrendStatus.PASS:
            disqualification_reasons.append(
                f"pretrend_{outcome.pretrend_status.value.lower()}"
            )
        for conf in active_confounders:
            tag = f"confounder:{conf.kind.lower()}"
            if tag not in disqualification_reasons:
                disqualification_reasons.append(tag)

        outcome_qualified = len(disqualification_reasons) == 0

        evidence = resolve_evidence_level(
            mature=mature,
            outcome=outcome,
            replicated=replicated,
            has_confounders=bool(active_confounders),
            evidence_assessable=outcome.evidence_assessable,
        )
        claim_effect = can_claim_effect(evidence)
        claim_causal = can_claim_causal(evidence)

        limitations = list(disqualification_reasons)

        recommendation = _recommend(
            kind=intervention.kind,
            claim_effect=claim_effect,
            incremental_gross_margin=outcome.incremental_gross_margin,
            iromi=outcome.iromi,
            outcome_qualified=outcome_qualified,
        )

        audit_event_id = str(uuid4())
        resolved_action_ref = outcome.action_ref or str(binding.get("action_ref") or "")
        resolved_action_version = outcome.action_version or str(binding.get("action_version") or "")
        resolved_dataset_version = outcome.dataset_version or str(binding.get("dataset_version") or "")
        resolved_snapshots = _dedupe_str_tuple(
            (*(binding.get("source_snapshot_ids") or ()), *outcome.source_snapshot_ids)
        )

        # Effect figures are only surfaced once an effect may be claimed; an
        # immature window yields a null estimate, never an overstated one.
        effect = EffectEvaluation(
            evaluated_at=evaluated_at,
            evidence_level=evidence,
            can_claim_effect=claim_effect,
            can_claim_causal=claim_causal,
            incremental_revenue=outcome.incremental_revenue if claim_effect else 0.0,
            incremental_gross_margin=outcome.incremental_gross_margin if claim_effect else 0.0,
            iromi=outcome.iromi if claim_effect else None,
            evaluation_method=outcome.evaluation_method,
            pretrend_status=outcome.pretrend_status,
            recommendation=recommendation,
            observation_mature=mature,
            limitations=tuple(limitations),
            outcome_qualified=outcome_qualified,
            disqualification_reasons=tuple(disqualification_reasons),
            action_ref=resolved_action_ref,
            action_version=resolved_action_version,
            source_module=outcome.source_module,
            tenant_id=resolved_tenant,
            control_store_ids=control_ids,
            confounders=active_confounders,
            source_snapshot_ids=resolved_snapshots,
            dataset_version=resolved_dataset_version,
            calculation_version=outcome.calculation_version,
            report_id=outcome.report_id,
            report_version=outcome.report_version,
            audit_event_id=audit_event_id,
        )

        evaluating = intervention.with_transition(
            to_status=InterventionStatus.EVALUATING,
            actor=actor,
            action="evaluate_effect",
            reason="effect evaluation started",
            correlation_id=correlation_id,
            effect=effect,
        )
        if mature:
            # Window is mature: advance to COMPLETED so the operator can close.
            saved = evaluating.with_transition(
                to_status=InterventionStatus.COMPLETED,
                actor=actor,
                action="complete",
                reason=f"evidence {evidence.value}",
                correlation_id=correlation_id,
            )
        else:
            # Window not yet mature: record the evaluation in EVALUATING but do
            # NOT advance to COMPLETED — the operator must not be able to close a
            # case whose outcome window has not settled (ODP-MOD-05 §7, ODP-ML-05 §6).
            saved = evaluating
        self._save_lifecycle(saved)

        label = LabelRecord(
            intervention_id=saved.intervention_id,
            store_id=saved.store_id,
            treatment_type=saved.kind.value,
            outcome_window_start=outcome_start,
            outcome_window_end=outcome_end,
            label_maturity_time=maturity_time,
            is_mature=mature,
            evidence_level=evidence,
            incremental_revenue=effect.incremental_revenue,
            incremental_gross_margin=effect.incremental_gross_margin,
            iromi=effect.iromi,
            measurement_method=outcome.measurement_method,
            can_claim_effect=claim_effect,
            can_claim_causal=claim_causal,
            action_ref=resolved_action_ref,
            action_version=resolved_action_version,
            source_module=outcome.source_module,
            tenant_id=resolved_tenant,
            control_store_ids=control_ids,
            confounders=active_confounders,
            source_snapshot_ids=resolved_snapshots,
            dataset_version=resolved_dataset_version,
            policy_version=bound_policy,
            calculation_version=outcome.calculation_version,
            outcome_qualified=outcome_qualified,
            disqualification_reasons=tuple(disqualification_reasons),
            report_id=outcome.report_id,
            report_version=outcome.report_version,
            audit_event_id=audit_event_id,
            correlation_id=correlation_id,
            external_delivery_executed=False,
        )
        for hook in self.label_hooks:
            hook(label)

        audit_extra: dict[str, Any] = {
            "evidence_level": evidence.value,
            "can_claim_effect": claim_effect,
            "can_claim_causal": claim_causal,
            "observation_mature": mature,
            "recommendation": recommendation.value,
            "label_written": len(self.label_hooks) > 0,
            "action_ref": resolved_action_ref,
            "action_version": resolved_action_version,
            "source_module": outcome.source_module,
            "source_snapshot_ids": list(resolved_snapshots),
            "dataset_version": resolved_dataset_version,
            "calculation_version": outcome.calculation_version,
            "outcome_window_start": outcome_start.isoformat(),
            "outcome_window_end": outcome_end.isoformat(),
            "label_maturity_time": maturity_time.isoformat(),
            "control_store_ids": list(control_ids),
            "confounder_ids": [c.event_id for c in active_confounders],
            "confounder_kinds": [c.kind for c in active_confounders],
            "outcome_qualified": outcome_qualified,
            "disqualification_reasons": list(disqualification_reasons),
            "report_id": outcome.report_id,
            "report_version": outcome.report_version,
            "external_delivery_executed": False,
        }
        if resolved_tenant is not None:
            audit_extra["tenant_id"] = resolved_tenant
        audit_event = self._audit(
            saved,
            action="evaluate_effect",
            outcome="completed" if mature else "evaluating",
            actor=actor,
            correlation_id=correlation_id,
            reason=f"evidence {evidence.value}",
            extra=audit_extra,
            event_id=audit_event_id,
        )
        return EffectEvaluationOutcome(
            intervention=saved,
            effect=effect,
            label=label,
            audit_event_id=audit_event.event_id,
        )

    # -- close / follow-up ------------------------------------------------

    def close_case(
        self,
        intervention_id: str,
        *,
        actor: str,
        disposition: CloseDisposition | str,
        reason: str,
        follow_up: bool = False,
        follow_up_kind: InterventionKind | str | None = None,
        correlation_id: str = "",
    ) -> Intervention:
        """Close a completed case, recording the operator disposition.

        Closing is the final human step of the loop: the operator reviews the
        matured effect + its recommendation and records why the case is being
        kept, reverted, iterated on, or escalated (a reason is mandatory —
        closing is a high-risk decision). When ``follow_up`` is set, a linked
        follow-up CANDIDATE is opened for the same store, scheduled after the
        original's observation window matures so the two treatments do not
        contaminate one another (ODP-ML-05 §7).
        """
        intervention = self._require(intervention_id)
        self._require_status(intervention, {InterventionStatus.COMPLETED}, "close")
        # Closing is only permitted once the effect evaluation is mature — an
        # operator must never disposition a case whose outcome window has not
        # settled, because the effect figures are not yet reliable (ODP-MOD-05 §7,
        # ODP-ML-05 §6). If evaluate_effect correctly guards COMPLETED behind
        # maturity, this check is defence-in-depth; it also guards any future code
        # path that reaches COMPLETED through an alternative route.
        if intervention.effect is not None and not intervention.effect.observation_mature:
            raise InterventionError(
                "cannot close: observation window has not matured "
                "(effect.observation_mature=False); wait until the window settles"
            )
        if not reason.strip():
            raise InterventionError("closing an intervention requires a reason")
        resolved_disposition = CloseDisposition(disposition)

        follow_up_ref: str | None = None
        if follow_up:
            follow = self._open_follow_up(
                intervention,
                actor=actor,
                follow_up_kind=follow_up_kind,
                correlation_id=correlation_id,
            )
            follow_up_ref = follow.intervention_id

        record = CloseRecord(
            disposition=resolved_disposition,
            actor=actor,
            reason=reason,
            closed_at=datetime.now(UTC),
            policy_version=self.policy_version,
            recommendation=(
                intervention.effect.recommendation.value if intervention.effect else ""
            ),
            follow_up_intervention_id=follow_up_ref,
        )
        updated = intervention.with_transition(
            to_status=InterventionStatus.CLOSED,
            actor=actor,
            action="close",
            reason=reason,
            correlation_id=correlation_id,
            close=record,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action="close",
            outcome="closed",
            actor=actor,
            correlation_id=correlation_id,
            reason=reason,
            extra={
                "disposition": resolved_disposition.value,
                "recommendation": record.recommendation,
                "follow_up_intervention_id": follow_up_ref,
            },
        )
        return updated

    def _open_follow_up(
        self,
        original: Intervention,
        *,
        actor: str,
        follow_up_kind: InterventionKind | str | None,
        correlation_id: str,
    ) -> Intervention:
        kind = InterventionKind(follow_up_kind) if follow_up_kind else original.kind
        # Start after the original's window has matured (or its planned end when
        # no window opened) so the follow-up does not overlap the original's
        # cooldown and contaminate attribution.
        if original.observation_window is not None:
            start = original.observation_window.maturity_time
        else:
            start = original.planned_end
        duration = original.planned_end - original.planned_start
        return self.open_case(
            store_id=original.store_id,
            kind=kind,
            trigger_ref=f"follow-up:{original.intervention_id}",
            expected_outcome=(
                f"follow-up of {original.intervention_id}: {original.expected_outcome}"
            ),
            planned_start=start,
            planned_end=start + duration,
            created_by=actor,
            correlation_id=correlation_id,
        )

    # -- adjust / replacement ---------------------------------------------

    def adjust_case(
        self,
        intervention_id: str,
        *,
        actor: str,
        reason: str,
        action_spec: dict[str, Any] | None = None,
        planned_start: datetime | None = None,
        planned_end: datetime | None = None,
        expected_outcome: str | None = None,
        window_spec: ObservationWindowSpec | None = None,
        rollback_plan: str | dict[str, Any] | None = None,
        expected_version: int | None = None,
        correlation_id: str = "",
    ) -> AdjustmentOutcome:
        """Adjust an active intervention with durable lineage (ODP-FR-INTV-006).

        Proposed remediation workflow stops the original in-flight intervention and opens
        a replacement intervention with durable lineage linking both cases (ODP-FR-INTV-006
        candidate technical readiness). This preserves observation windows and clean causal
        attribution while retaining the original intervention parameters, reason, actor,
        policy version, and rollback specifications.
        """
        original = self._require(intervention_id)
        self._check_version(original, expected_version)
        self._require_status(original, ACTIVE_INTERVENTION_STATUSES, "adjust")
        self._guard_source_binding(original, action_spec)
        source_owner = self._outcome_source_owner(original)
        if source_owner is not None:
            # The replacement would be a different, separately approved action,
            # while one handoff/round has exactly one recipient. Copying the
            # binding leaves two claimants and no case able to take the result.
            raise InterventionError(
                f"source binding belongs to this case's {source_owner} action and cannot move to a "
                f"replacement; stop or roll back the case and start a new {source_owner} action"
            )
        if not reason.strip():
            raise InterventionError("adjusting an intervention requires a reason")

        # Conflict check for rollback_plan in arguments vs action_spec
        if (
            rollback_plan is not None
            and action_spec is not None
            and "rollback_plan" in action_spec
            and rollback_plan != action_spec["rollback_plan"]
        ):
            raise InterventionError(
                "conflicting rollback_plan provided in arguments and action_spec"
            )

        merged_action_spec = dict(original.action_spec) if original.action_spec else {}
        if action_spec is not None:
            merged_action_spec.update(action_spec)

        if rollback_plan is not None:
            effective_rollback = rollback_plan
            merged_action_spec["rollback_plan"] = rollback_plan
        elif action_spec is not None and "rollback_plan" in action_spec:
            effective_rollback = action_spec["rollback_plan"]
        elif original.action_spec and "rollback_plan" in original.action_spec:
            effective_rollback = original.action_spec["rollback_plan"]
            merged_action_spec["rollback_plan"] = effective_rollback
        else:
            effective_rollback = None

        now = datetime.now(UTC)
        replacement_id = str(uuid4())

        adjustment_record = AdjustmentRecord(
            predecessor_id=original.intervention_id,
            replacement_id=replacement_id,
            actor=actor,
            reason=reason,
            adjusted_at=now,
            policy_version=self.policy_version,
            rollback_plan=effective_rollback,
        )

        new_start = planned_start or now
        try:
            duration = original.planned_end - original.planned_start
            new_end = planned_end or (new_start + duration)
        except (OverflowError, ValueError) as exc:
            raise InterventionError(
                f"adjusted planned dates exceed valid range: {exc}"
            ) from exc

        replacement = new_intervention(
            store_id=original.store_id,
            kind=original.kind,
            trigger_ref=f"adjust:{original.intervention_id}",
            expected_outcome=expected_outcome
            or f"adjusted from {original.intervention_id}: {original.expected_outcome}",
            planned_start=new_start,
            planned_end=new_end,
            created_by=actor,
            window_spec=window_spec or original.window_spec,
            action_spec=merged_action_spec,
            policy_version=self.policy_version,
            intervention_id=replacement_id,
            predecessor_id=original.intervention_id,
            adjustment=adjustment_record,
        )

        with self._atomic_lineage_write():
            # Inside the transaction / atomic lock, re-fetch and re-validate the original
            # state to guarantee storage-level CAS and prevent concurrent stale revisions
            # from creating duplicate replacements or broken one-way lineages.
            fresh_original = self._require(intervention_id, for_update=True)
            if fresh_original.replacement_id is not None:
                raise InterventionError(
                    f"stale update: intervention {intervention_id} is already stopped and replaced by {fresh_original.replacement_id}"
                )
            if fresh_original.status != original.status or fresh_original.status not in ACTIVE_INTERVENTION_STATUSES:
                raise InterventionError(
                    f"stale update: intervention {intervention_id} status changed from {original.status.value} to {fresh_original.status.value}"
                )
            expected = expected_version if expected_version is not None else original.version
            self._check_version(fresh_original, expected)

            stopped_original = fresh_original.with_transition(
                to_status=InterventionStatus.STOPPED,
                actor=actor,
                action="adjust",
                reason=f"adjusted by replacement {replacement_id}: {reason}",
                correlation_id=correlation_id,
                replacement_id=replacement_id,
                adjustment=adjustment_record,
            )

            # The replacement is written first so its ``predecessor_id`` always
            # resolves against a row that already exists, which is exactly what
            # makes a failure on the second write dangerous: the replacement
            # would be live while the original stayed active -- two running
            # cases for one store, and a lineage that only points one way.
            # Either both land or neither does.
            self._save_lifecycle(replacement)
            self._save_lifecycle(stopped_original)

        # Audit is appended only after the lineage it describes is durable, and
        # is never rolled back with it: the log is append-only, so a failed
        # adjustment must leave no audit trace rather than a compensating one.
        self._audit(
            stopped_original,
            action="adjust",
            outcome="stopped",
            actor=actor,
            correlation_id=correlation_id,
            reason=reason,
            extra={
                "replacement_id": replacement_id,
                "policy_version": self.policy_version,
                "rollback_plan": effective_rollback,
                "version": stopped_original.version,
            },
        )
        audit_event = self._audit(
            replacement,
            action="create",
            outcome="candidate",
            actor=actor,
            correlation_id=correlation_id,
            reason=f"adjusted from {original.intervention_id}: {reason}",
            extra={
                "predecessor_id": original.intervention_id,
                "policy_version": self.policy_version,
                "rollback_plan": effective_rollback,
                "version": replacement.version,
            },
        )
        return AdjustmentOutcome(
            original=stopped_original,
            replacement=replacement,
            audit_event_id=audit_event.event_id,
        )

    def _atomic_lineage_write(self) -> AbstractContextManager[None]:
        """Context manager that makes the adjustment's two saves all-or-nothing.

        Both shipped repositories provide ``atomic``. A repository that does
        not cannot express "stop the original and open the replacement as one
        unit", and silently degrading to two independent saves is what produces
        half-written lineage, so the adjustment is refused before anything is
        written rather than after.
        """
        atomic = getattr(self.repository, "atomic", None)
        if not callable(atomic):
            raise InterventionError(
                "adjusting an intervention needs a repository that can persist the "
                "stop and its replacement atomically; "
                f"{type(self.repository).__name__} does not provide atomic()"
            )
        return atomic()

    def adjust(self, *args: Any, **kwargs: Any) -> AdjustmentOutcome:
        """Alias for adjust_case."""
        return self.adjust_case(*args, **kwargs)

    # -- stop / rollback --------------------------------------------------

    def stop(
        self,
        intervention_id: str,
        *,
        actor: str,
        reason: str,
        correlation_id: str = "",
    ) -> Intervention:
        return self._terminate(
            intervention_id,
            target=InterventionStatus.STOPPED,
            action="stop",
            actor=actor,
            reason=reason,
            correlation_id=correlation_id,
            allowed=ACTIVE_INTERVENTION_STATUSES,
        )

    def rollback(
        self,
        intervention_id: str,
        *,
        actor: str,
        reason: str,
        correlation_id: str = "",
    ) -> Intervention:
        return self._terminate(
            intervention_id,
            target=InterventionStatus.ROLLED_BACK,
            action="rollback",
            actor=actor,
            reason=reason,
            correlation_id=correlation_id,
            allowed={
                InterventionStatus.EXECUTING,
                InterventionStatus.OBSERVING,
                InterventionStatus.EVALUATING,
            },
        )

    def _terminate(
        self,
        intervention_id: str,
        *,
        target: InterventionStatus,
        action: str,
        actor: str,
        reason: str,
        correlation_id: str,
        allowed: set[InterventionStatus],
    ) -> Intervention:
        intervention = self._require(intervention_id)
        self._require_status(intervention, allowed, action)
        if not reason.strip():
            raise InterventionError(f"{action} requires a reason")
        updated = intervention.with_transition(
            to_status=target,
            actor=actor,
            action=action,
            reason=reason,
            correlation_id=correlation_id,
        )
        self._save_lifecycle(updated)
        self._audit(
            updated,
            action=action,
            outcome=target.value.lower(),
            actor=actor,
            correlation_id=correlation_id,
            reason=reason,
        )
        return updated

    # -- queries ----------------------------------------------------------

    def get(self, intervention_id: str) -> Intervention | None:
        return self.repository.get(intervention_id)

    def list_all(self) -> list[Intervention]:
        return self.repository.list_all()

    def list_by_store(self, store_id: str) -> list[Intervention]:
        return self.repository.list_by_store(store_id)

    def list_cases(
        self,
        *,
        store_id: str | None = None,
        assigned_to: str | None = None,
        status: InterventionStatus | str | None = None,
        kind: InterventionKind | str | None = None,
    ) -> list[Intervention]:
        items = self.repository.list_by_store(store_id) if store_id else self.repository.list_all()
        if assigned_to:
            items = [i for i in items if i.assigned_to == assigned_to]
        if status:
            target_status = InterventionStatus(status)
            items = [i for i in items if i.status == target_status]
        if kind:
            target_kind = InterventionKind(kind)
            items = [i for i in items if i.kind == target_kind]
        return items

    def get_action_outcome_readback(
        self,
        intervention_id: str,
        *,
        tenant_id: str | None = None,
    ) -> ActionOutcomeReadback | None:
        """Read back an action-outcome linkage from existing repository, labels, and audit."""
        intervention = self.repository.get(intervention_id)
        if intervention is None:
            return None
        if tenant_id is not None:
            case_tenant = self._resolve_case_tenant_for_readback(intervention)
            if case_tenant != tenant_id:
                return None
        label = self._read_label(intervention.intervention_id)
        if tenant_id is not None and label is not None and label.tenant_id is not None:
            if label.tenant_id != tenant_id:
                return None
        events = self._events_for_intervention(intervention.intervention_id, tenant_id=tenant_id)
        return ActionOutcomeReadback(
            intervention=intervention,
            outcome=intervention.outcome,
            effect=intervention.effect,
            label=label,
            audit_events=events,
        )

    def query_action_outcomes(
        self,
        *,
        tenant_id: str | None = None,
        store_id: str | None = None,
        action_ref: str | None = None,
        action_version: str | None = None,
        snapshot_id: str | None = None,
        observation_start: datetime | None = None,
        observation_end: datetime | None = None,
        label_matured_by: datetime | None = None,
        calculation_version: str | None = None,
        audit_event_id: str | None = None,
        correlation_id: str | None = None,
        qualified_only: bool = False,
        mature_only: bool = False,
    ) -> list[ActionOutcomeReadback]:
        """Query action-outcome readbacks across existing repositories without a second registry.

        ``observation_start``/``observation_end`` bound the measured period, the
        same values a label reports as its outcome window. The later settlement
        deadline is a separate question, asked with ``label_matured_by``.
        """
        items = self.repository.list_by_store(store_id) if store_id else self.repository.list_all()
        results: list[ActionOutcomeReadback] = []
        for item in items:
            readback = self.get_action_outcome_readback(
                item.intervention_id, tenant_id=tenant_id
            )
            if readback is None:
                continue
            outcome = readback.outcome
            effect = readback.effect
            label = readback.label
            binding = self._action_binding(item)
            item_action_ref = (
                (effect.action_ref if effect else "")
                or (outcome.action_ref if outcome else "")
                or (label.action_ref if label else "")
                or str(binding.get("action_ref") or "")
            )
            if action_ref is not None and item_action_ref != action_ref:
                continue
            item_action_version = (
                (effect.action_version if effect else "")
                or (outcome.action_version if outcome else "")
                or (label.action_version if label else "")
                or str(binding.get("action_version") or "")
            )
            if action_version is not None and item_action_version != action_version:
                continue
            item_snapshots = _dedupe_str_tuple(
                (
                    *(effect.source_snapshot_ids if effect else ()),
                    *(outcome.source_snapshot_ids if outcome else ()),
                    *(label.source_snapshot_ids if label else ()),
                    *(binding.get("source_snapshot_ids") or ()),
                )
            )
            if snapshot_id is not None and snapshot_id not in item_snapshots:
                continue
            window = item.observation_window
            period = (
                outcome.observation_period(window) if outcome is not None and window is not None
                else (window.opened_at, window.outcome_window_end, window.maturity_time)
                if window is not None else None
            )
            if observation_start is not None:
                if period is None or period[0] < observation_start:
                    continue
            if observation_end is not None:
                if period is None or period[1] > observation_end:
                    continue
            if label_matured_by is not None:
                if period is None or period[2] > label_matured_by:
                    continue
            item_calc_version = (
                (effect.calculation_version if effect else "")
                or (outcome.calculation_version if outcome else "")
                or (label.calculation_version if label else "")
            )
            if calculation_version is not None and item_calc_version != calculation_version:
                continue
            if audit_event_id is not None:
                event_ids = {event.event_id for event in readback.audit_events}
                if effect and effect.audit_event_id:
                    event_ids.add(effect.audit_event_id)
                if label and label.audit_event_id:
                    event_ids.add(label.audit_event_id)
                if audit_event_id not in event_ids:
                    continue
            if correlation_id is not None:
                if not any(event.correlation_id == correlation_id for event in readback.audit_events):
                    continue
            if qualified_only and (effect is None or not effect.outcome_qualified):
                continue
            if mature_only and (effect is None or not effect.observation_mature):
                continue
            results.append(readback)
        return results

    # -- internals --------------------------------------------------------

    @staticmethod
    def _guard_no_bandit_activation(action_spec: dict[str, Any] | None) -> None:
        if not isinstance(action_spec, dict):
            return
        if action_spec.get("exploration_enabled") is True:
            raise InterventionError("bandit exploration activation is prohibited")
        nested = action_spec.get("action_outcome_binding")
        if isinstance(nested, dict) and nested.get("exploration_enabled") is True:
            raise InterventionError("bandit exploration activation is prohibited")

    @staticmethod
    def _guard_source_binding(
        intervention: Intervention | None, action_spec: dict[str, Any] | None
    ) -> None:
        """The PriceOps handoff owns this identity; repeating it unchanged is fine.

        ``None`` is a case that does not exist yet, so it has nothing to repeat.
        """
        owned = intervention.action_spec if intervention is not None else {}
        for key in (
            "action_outcome_binding",
            "priceops_plan_id",
            "priceops_handoff_id",
            "priceops_execution_id",
            "label_registry_entry_id",
        ):
            if key in (action_spec or {}) and (
                key not in owned or action_spec[key] != owned[key]
            ):
                raise InterventionError(f"source binding is server-owned and cannot be changed: {key}")

    def _outcome_source_owner(self, intervention: Intervention) -> str | None:
        """Which module's persisted record owns this case's single outcome."""
        if "campaign_budget_binding" in intervention.action_spec:
            return "adlift"
        binding = self._action_binding(intervention)
        # A PriceOps claim without its handoff is refused, not downgraded to a
        # manual case that skips the source check.
        return "priceops" if binding.get("handoff_id") or binding.get("source_module") == "priceops" else None

    @staticmethod
    def _action_binding(intervention: Intervention) -> dict[str, Any]:
        binding = intervention.action_spec.get("action_outcome_binding")
        return dict(binding) if isinstance(binding, dict) else {}

    def _resolve_bound_tenant(self, intervention: Intervention) -> str | None:
        candidates: list[str] = []
        verified = self._verified_command_context.get()
        if verified is not None:
            candidates.append(verified[0])
        action_binding = self._action_binding(intervention)
        if action_binding.get("tenant_id"):
            candidates.append(str(action_binding["tenant_id"]))
        budget_binding = intervention.action_spec.get("campaign_budget_binding")
        if isinstance(budget_binding, dict) and budget_binding.get("tenant_id"):
            candidates.append(str(budget_binding["tenant_id"]))
        unique = list(dict.fromkeys(candidates))
        if len(unique) > 1:
            raise InterventionError("cross-tenant binding mismatch on intervention")
        return unique[0] if unique else None

    def _resolve_case_tenant_for_readback(self, intervention: Intervention) -> str | None:
        if intervention.effect and intervention.effect.tenant_id:
            return intervention.effect.tenant_id
        if intervention.outcome and intervention.outcome.tenant_id:
            return intervention.outcome.tenant_id
        bound = self._resolve_bound_tenant(intervention)
        if bound is not None:
            return bound
        for event in self._events_for_intervention(intervention.intervention_id):
            tenant = event.metadata.get("tenant_id")
            if isinstance(tenant, str) and tenant:
                return tenant
        return None

    def _read_label(self, intervention_id: str) -> LabelRecord | None:
        for hook in self.label_hooks:
            getter = getattr(hook, "get", None)
            if callable(getter):
                label = getter(intervention_id)
                if label is not None:
                    return label
        return None

    def _events_for_intervention(
        self, intervention_id: str, *, tenant_id: str | None = None
    ) -> tuple[AuditEvent, ...]:
        resource = f"intervention/{intervention_id}"
        events = self.audit_log.list_events(tenant_id=tenant_id)
        return tuple(
            event
            for event in events
            if event.event_type == "intervention.lifecycle.v1" and event.resource == resource
        )

    @staticmethod
    def _outcome_fingerprint(outcome: InterventionOutcome) -> tuple[Any, ...]:
        return (
            outcome.action_ref,
            outcome.action_version,
            outcome.source_module,
            outcome.tenant_id,
            outcome.dataset_version,
            outcome.calculation_version,
            outcome.incremental_revenue,
            outcome.incremental_gross_margin,
            outcome.has_control_group,
            outcome.pretrend_status,
            outcome.treatment_store_count,
            outcome.control_store_count,
            outcome.evaluation_method,
            outcome.randomized,
            outcome.ad_spend,
            outcome.measurement_method,
            outcome.report_id,
            outcome.report_version,
            outcome.source_snapshot_ids,
            outcome.treatment_store_ids,
            outcome.control_store_ids,
            outcome.confounders,
            outcome.evidence_assessable,
            outcome.insufficiency_reason,
            outcome.source_outcome_window,
            outcome.source_label_maturity_time,
            outcome.source_record_sha256,
        )

    def _detect_overlapping_confounders(
        self,
        intervention: Intervention,
        *,
        started_at: datetime,
        ended_at: datetime,
        relevant_stores: set[str],
    ) -> list[ConfounderEvent]:
        """Other treatments actually in force during the measured period.

        Status is not exposure: a treatment stopped or rolled back today still
        ran until then, and that overlap stays in the observed figures.
        """
        findings: list[ConfounderEvent] = []
        seen_ids: set[str] = set()
        for store_id in sorted(relevant_stores):
            for other in self.repository.list_by_store(store_id):
                if (
                    other.intervention_id == intervention.intervention_id
                    or other.intervention_id in seen_ids
                ):
                    continue
                exposure = other.exposure_period()
                if exposure is None or not windows_overlap(started_at, ended_at, *exposure):
                    continue
                seen_ids.add(other.intervention_id)
                kind = (
                    "concurrent_promotion"
                    if other.kind is InterventionKind.PROMOTION
                    else "equipment_outage"
                    if other.kind in {InterventionKind.MAINTENANCE, InterventionKind.EXTERNAL_SHOCK}
                    else "overlapping_intervention"
                )
                findings.append(
                    ConfounderEvent(
                        event_id=f"overlap:{other.intervention_id}",
                        kind=kind,
                        store_id=other.store_id,
                        started_at=exposure[0],
                        ended_at=exposure[1],
                        severity="blocking",
                        source_ref=other.intervention_id,
                        description=f"overlapping {other.kind.value} intervention",
                    )
                )
        return findings

    @staticmethod
    def _check_version(intervention: Intervention, expected_version: int | None) -> None:
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise InterventionError("stale update: expected version must be a positive integer")
        if expected_version is not None:
            require_positive_intervention_version(intervention.version)
        if expected_version is not None and intervention.version != expected_version:
            raise InterventionError(
                f"stale update: expected version {expected_version}, current is {intervention.version}"
            )

    def _require(self, intervention_id: str, *, for_update: bool = False) -> Intervention:
        if for_update:
            get_fn = getattr(self.repository, "get_for_update", None)
            if callable(get_fn):
                intervention = get_fn(intervention_id)
            else:
                try:
                    intervention = self.repository.get(intervention_id, for_update=True)
                except TypeError:
                    intervention = self.repository.get(intervention_id)
        else:
            intervention = self.repository.get(intervention_id)
        if intervention is None:
            raise InterventionError(f"unknown intervention {intervention_id}")
        return intervention

    @staticmethod
    def _require_status(
        intervention: Intervention,
        allowed: set[InterventionStatus],
        action: str,
    ) -> None:
        if intervention.status not in allowed:
            raise InterventionError(
                f"cannot {action} on intervention in status {intervention.status.value}"
            )

    def _audit(
        self,
        intervention: Intervention,
        *,
        action: str,
        outcome: str,
        actor: str,
        correlation_id: str,
        reason: str,
        extra: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> AuditEvent:
        metadata: dict[str, Any] = {
            "store_id": intervention.store_id,
            "kind": intervention.kind.value,
            "status": intervention.status.value,
            "policy_version": intervention.policy_version,
            "reason": reason,
        }
        if extra:
            metadata.update(extra)
        verified = self._verified_command_context.get()
        if verified is not None:
            require_positive_intervention_version(intervention.version)
            if actor != verified[1]:
                raise InterventionError("command actor differs from authenticated Principal")
            metadata.update(tenant_id=verified[0], actor_subject_id=verified[1],
                actor_evidence="authenticated_principal.v1")
        event_kwargs: dict[str, Any] = {}
        if event_id is not None:
            event_kwargs["event_id"] = event_id
        return self.audit_log.record(
            AuditEvent(
                event_type="intervention.lifecycle.v1",
                actor=actor,
                action=action,
                resource=f"intervention/{intervention.intervention_id}",
                outcome=outcome,
                correlation_id=correlation_id,
                metadata=metadata,
                **event_kwargs,
            )
        )


__all__ = [
    "IROMI_BREAKEVEN",
    "ActionOutcomeReadback",
    "AdjustmentOutcome",
    "EffectEvaluationOutcome",
    "InterventionWorkflow",
    "LabelRegistryHook",
]
