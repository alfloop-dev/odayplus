"""Observation-window maturity sweep worker.

Combines the ``reward-window-worker`` / ``outcome-collector`` /
``effect-evaluation-worker`` responsibilities (ODP-MOD-05 §10): it scans
observing and evaluating interventions, finds those whose observation window has matured, and
optionally evaluates their effect so a mature label is written back to the Label
Registry without manual intervention.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from modules.adlift.domain.campaign import (
    CampaignConflict,
    CampaignForbidden,
    CampaignNotFound,
    CampaignUnavailable,
)
from modules.intervention.application.workflow import InterventionWorkflow
from modules.intervention.domain.lifecycle import (
    ConfounderEvent,
    Intervention,
    InterventionError,
    InterventionKind,
    InterventionStatus,
)


@dataclass
class ObservationSweepResult:
    job_id: str
    swept_at: datetime
    matured_ids: tuple[str, ...]
    pending_ids: tuple[str, ...]
    evaluated_ids: tuple[str, ...]
    status: str = "SUCCEEDED"
    collected_ids: tuple[str, ...] = ()
    qualified_ids: tuple[str, ...] = ()
    disqualified_ids: tuple[str, ...] = ()
    skipped_ids: tuple[str, ...] = ()
    skip_reasons: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "swept_at": self.swept_at.isoformat(),
            "matured_ids": list(self.matured_ids),
            "pending_ids": list(self.pending_ids),
            "evaluated_ids": list(self.evaluated_ids),
            "collected_ids": list(self.collected_ids),
            "qualified_ids": list(self.qualified_ids),
            "disqualified_ids": list(self.disqualified_ids),
            "skipped_ids": list(self.skipped_ids),
            "skip_reasons": dict(self.skip_reasons),
        }


def _resolve_priceops_plan_id(intervention: Intervention) -> str | None:
    action_binding = intervention.action_spec.get("action_outcome_binding")
    if isinstance(action_binding, dict) and action_binding.get("action_ref"):
        return str(action_binding["action_ref"])
    if intervention.action_spec.get("priceops_plan_id"):
        return str(intervention.action_spec["priceops_plan_id"])
    if intervention.trigger_ref.startswith("priceops:"):
        return intervention.trigger_ref.removeprefix("priceops:") or None
    return None


def run_observation_sweep(
    workflow: InterventionWorkflow,
    *,
    job_id: str,
    now: datetime,
    actor: str = "observation-worker",
    auto_evaluate: bool = False,
    tenant_id: str | None = None,
    adlift_repository: Any = None,
    priceops_repository: Any = None,
    confounders: Iterable[ConfounderEvent] = (),
    expected_policy_version: str | None = None,
    expected_dataset_version: str | None = None,
    correlation_id: str = "",
) -> ObservationSweepResult:
    """Sweep observing and evaluating interventions for matured observation windows.

    ``matured_ids`` are eligible interventions whose window has matured;
    ``pending_ids`` are still inside their window. When ``auto_evaluate`` is set,
    matured interventions that already have a collected outcome (or can pull one
    from ``adlift_repository`` / ``priceops_repository``) are evaluated and
    appear in ``evaluated_ids``.
    """
    matured: list[str] = []
    pending: list[str] = []
    evaluated: list[str] = []
    collected: list[str] = []
    qualified: list[str] = []
    disqualified: list[str] = []
    skipped: list[str] = []
    skip_reasons: dict[str, str] = {}
    confounder_list = tuple(confounders)
    effective_cid = correlation_id or f"sweep:{job_id}"

    for intervention in workflow.list_all():
        if intervention.status not in (
            InterventionStatus.OBSERVING,
            InterventionStatus.EVALUATING,
        ):
            continue
        if tenant_id is not None:
            case_tenant = workflow._resolve_case_tenant_for_readback(intervention)
            if case_tenant != tenant_id:
                skipped.append(intervention.intervention_id)
                skip_reasons[intervention.intervention_id] = "cross_tenant"
                continue
        window = intervention.observation_window
        if window is None:
            continue
        maturity_time = (
            intervention.outcome.observation_period(window)[2]
            if intervention.outcome is not None else window.maturity_time
        )
        if now < maturity_time:
            pending.append(intervention.intervention_id)
            continue

        matured.append(intervention.intervention_id)
        if not auto_evaluate:
            continue

        current = intervention
        if current.kind is InterventionKind.AD_CAMPAIGN and (
            current.outcome is None or "campaign_budget_binding" in current.action_spec
        ):
            # Use the same canonical source-to-result transaction as direct
            # writeback. An unlocked source check followed by separate native
            # saves can race a configuration/analysis/native command.
            from modules.adlift.application.incrementality import AdLiftService

            try:
                authority = workflow.campaign_budget_authority
                if authority is None:
                    raise InterventionError("canonical campaign authority required for auto-collection")
                if adlift_repository is not None and adlift_repository is not authority.reports:
                    raise InterventionError("AdLift sweep requires the canonical report owner")
                binding = current.action_spec.get("campaign_budget_binding", {})
                result = AdLiftService(repository=authority.reports, intervention_workflow=workflow).writeback_to_intervention(
                    current.intervention_id,
                    campaign_id=binding.get("campaign_id", ""),
                    actor=actor, now=now, tenant_id=tenant_id,
                    extra_confounders=confounder_list,
                    expected_policy_version=expected_policy_version,
                    expected_dataset_version=expected_dataset_version,
                    correlation_id=effective_cid,
                )
                if current.outcome is None and not result.replayed:
                    collected.append(current.intervention_id)
                if not result.observation_mature:
                    matured.remove(current.intervention_id)
                    pending.append(current.intervention_id)
                elif not result.replayed:
                    evaluated.append(current.intervention_id)
                    (qualified if result.outcome_qualified else disqualified).append(current.intervention_id)
            except (InterventionError, CampaignConflict, CampaignForbidden, CampaignNotFound, CampaignUnavailable) as exc:
                skipped.append(current.intervention_id)
                skip_reasons[current.intervention_id] = str(exc)
            continue
        if current.outcome is None:
            if current.kind is InterventionKind.PRICE_CHANGE and priceops_repository is not None:
                plan_id = _resolve_priceops_plan_id(current)
                try:
                    with workflow.priceops_source_context(current.intervention_id):
                        # A caller-supplied reader is not production authority.
                        # Read from the same locked source owner as collection.
                        source = workflow.priceops_repository or priceops_repository
                        evaluation = source.get_evaluation(plan_id) if plan_id else None
                        if evaluation is not None:
                            current = workflow.collect_priceops_outcome(
                                current.intervention_id,
                                evaluation=evaluation,
                                actor=actor,
                                confounders=confounder_list,
                                expected_policy_version=expected_policy_version,
                                expected_dataset_version=expected_dataset_version,
                                tenant_id=tenant_id,
                                idempotency_key=(
                                    f"sweep:{job_id}:{current.intervention_id}"
                                    f":{evaluation.evaluation_id}"
                                ),
                                correlation_id=effective_cid,
                            )
                            collected.append(current.intervention_id)
                except InterventionError as exc:
                    skipped.append(current.intervention_id)
                    skip_reasons[current.intervention_id] = str(exc)
                    continue

        if current.outcome is not None:
            # Auto-collection may reveal a later source settlement deadline.
            if now < current.outcome.observation_period(window)[2]:
                matured.remove(current.intervention_id)
                pending.append(current.intervention_id)
                continue
            try:
                eval_outcome = workflow.evaluate_effect(
                    current.intervention_id,
                    actor=actor,
                    now=now,
                    tenant_id=tenant_id,
                    extra_confounders=confounder_list,
                    expected_policy_version=expected_policy_version,
                    expected_dataset_version=expected_dataset_version,
                    correlation_id=effective_cid,
                )
            except InterventionError as exc:
                skipped.append(current.intervention_id)
                skip_reasons[current.intervention_id] = str(exc)
                continue
            evaluated.append(current.intervention_id)
            if eval_outcome.effect.outcome_qualified:
                qualified.append(current.intervention_id)
            else:
                disqualified.append(current.intervention_id)

    return ObservationSweepResult(
        job_id=job_id,
        swept_at=now,
        matured_ids=tuple(matured),
        pending_ids=tuple(pending),
        evaluated_ids=tuple(evaluated),
        collected_ids=tuple(collected),
        qualified_ids=tuple(qualified),
        disqualified_ids=tuple(disqualified),
        skipped_ids=tuple(skipped),
        skip_reasons=skip_reasons,
    )


__all__ = ["ObservationSweepResult", "run_observation_sweep"]
