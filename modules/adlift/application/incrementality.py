from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from models.shared_ml.production_runtime import (
    ProductionExecutionConfigurationError,
    production_execution_required,
)
from modules.adlift.domain.campaign import (
    CampaignConflict,
    CampaignForbidden,
    CampaignNotFound,
    CampaignUnavailable,
)
from modules.adlift.domain.incrementality import (
    AdCampaign,
    IncrementalityReport,
    run_incrementality,
)
from modules.adlift.infrastructure.repositories import InMemoryAdLiftRepository
from modules.intervention.domain.lifecycle import (
    CALCULATION_VERSION,
    InterventionError,
    InterventionStatus,
)


@dataclass(frozen=True)
class AdLiftResult:
    reports: tuple[IncrementalityReport, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"reports": [report.to_dict() for report in self.reports]}


@dataclass(frozen=True)
class AdLiftWritebackOutcome:
    campaign_id: str
    report_id: str
    report_version: int
    intervention_id: str
    store_id: str
    status: str
    observation_mature: bool
    outcome_qualified: bool
    disqualification_reasons: tuple[str, ...]
    calculation_version: str
    source_snapshot_ids: tuple[str, ...]
    audit_event_id: str
    replayed: bool = False
    external_delivery_executed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "report_id": self.report_id,
            "report_version": self.report_version,
            "intervention_id": self.intervention_id,
            "store_id": self.store_id,
            "status": self.status,
            "observation_mature": self.observation_mature,
            "outcome_qualified": self.outcome_qualified,
            "disqualification_reasons": list(self.disqualification_reasons),
            "calculation_version": self.calculation_version,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "audit_event_id": self.audit_event_id,
            "replayed": self.replayed,
            "external_delivery_executed": self.external_delivery_executed,
        }


class AdLiftService:
    def __init__(
        self,
        *,
        repository: InMemoryAdLiftRepository | None = None,
        runtime_mode: str | None = None,
        intervention_workflow: Any = None,
    ) -> None:
        self.production_required = production_execution_required(runtime_mode)
        strict_production_composition = runtime_mode is not None and self.production_required
        if strict_production_composition and (
            repository is None or isinstance(repository, InMemoryAdLiftRepository)
        ):
            raise ProductionExecutionConfigurationError(
                "AdLift production requires an injected durable repository"
            )
        self.repository = repository or InMemoryAdLiftRepository()
        self.intervention_workflow = intervention_workflow

    def evaluate(
        self,
        campaigns: Iterable[AdCampaign | Mapping[str, Any]],
        *,
        generated_at: datetime | None = None,
    ) -> AdLiftResult:
        reports = tuple(
            self.repository.save_report(
                run_incrementality(campaign, generated_at=generated_at)
                if not self.production_required
                else run_incrementality(
                    campaign,
                    generated_at=generated_at,
                    require_statsmodels=True,
                )
            )
            for campaign in campaigns
        )
        return AdLiftResult(reports=reports)

    def writeback_to_intervention(
        self,
        intervention_id: str,
        *,
        campaign_id: str,
        actor: str,
        workflow: Any = None,
        report: IncrementalityReport | None = None,
        now: datetime | None = None,
        evaluate: bool = True,
        replicated: bool = False,
        tenant_id: str | None = None,
        dataset_version: str = "",
        action_version: str | None = None,
        extra_confounders: Iterable[Any] = (),
        expected_policy_version: str | None = None,
        expected_action_version: str | None = None,
        expected_dataset_version: str | None = None,
        expected_snapshot_ids: Iterable[str] | None = None,
        idempotency_key: str | None = None,
        correlation_id: str = "",
    ) -> AdLiftWritebackOutcome:
        """Atomically consume a canonical report and persist its native result."""
        active_workflow = workflow or self.intervention_workflow
        if active_workflow is None:
            raise ValueError("intervention_workflow is required for AdLift writeback")
        authority = active_workflow.campaign_budget_authority
        transaction = (
            authority.outcome_write_context(active_workflow, intervention_id, tenant_id=tenant_id)
            if authority is not None else nullcontext()
        )
        try:
            with transaction:
                return self._writeback_report(
                    intervention_id, campaign_id=campaign_id, actor=actor, workflow=active_workflow,
                    report=report, now=now, evaluate=evaluate, replicated=replicated,
                    tenant_id=tenant_id, dataset_version=dataset_version, action_version=action_version,
                    extra_confounders=extra_confounders, expected_policy_version=expected_policy_version,
                    expected_action_version=expected_action_version,
                    expected_dataset_version=expected_dataset_version,
                    expected_snapshot_ids=expected_snapshot_ids, idempotency_key=idempotency_key,
                    correlation_id=correlation_id,
                )
        except (CampaignConflict, CampaignForbidden, CampaignNotFound, CampaignUnavailable) as exc:
            raise InterventionError(str(exc)) from exc

    def _writeback_report(
        self,
        intervention_id: str,
        *,
        campaign_id: str,
        actor: str,
        workflow: Any,
        report: IncrementalityReport | None,
        now: datetime | None,
        evaluate: bool,
        replicated: bool,
        tenant_id: str | None,
        dataset_version: str,
        action_version: str | None,
        extra_confounders: Iterable[Any],
        expected_policy_version: str | None,
        expected_action_version: str | None,
        expected_dataset_version: str | None,
        expected_snapshot_ids: Iterable[str] | None,
        idempotency_key: str | None,
        correlation_id: str,
    ) -> AdLiftWritebackOutcome:
        """The existing writeback rules, under the canonical source/write lock."""
        active_workflow = workflow
        if active_workflow is None:
            raise ValueError("intervention_workflow is required for AdLift writeback")

        existing = active_workflow.get(intervention_id)
        if existing is None:
            raise InterventionError(f"unknown intervention {intervention_id}")
        authority = active_workflow.campaign_budget_authority
        if authority is not None:
            if self.repository is not authority.reports:
                raise InterventionError("AdLift writeback requires the canonical report owner")
            try:
                active_report, declared_version = authority.report_for_intervention(
                    existing, tenant_id=tenant_id, report=report)
            except (CampaignConflict, CampaignForbidden, CampaignNotFound, CampaignUnavailable) as exc:
                raise InterventionError(str(exc)) from exc
            if dataset_version and dataset_version != declared_version:
                raise InterventionError("version drift detected: dataset_version differs from readiness")
            dataset_version = declared_version
        else:
            if "campaign_budget_binding" in existing.action_spec:
                raise InterventionError("canonical campaign authority required for bound case")
            if report is None:
                raise InterventionError("explicit persisted report or canonical campaign authority required")
            active_report = report
        if active_report.campaign_id != campaign_id:
            raise InterventionError(
                f"version drift detected: report campaign {active_report.campaign_id!r} != {campaign_id!r}"
            )
        if authority is None:
            persisted_matches = [
                item for item in self.repository.history(campaign_id)
                if item.report_id == active_report.report_id
                and item.report_version == active_report.report_version
            ]
            if not persisted_matches:
                raise InterventionError(
                    f"unpersisted AdLift report {active_report.report_id!r} v{active_report.report_version}"
                )
            if len(persisted_matches) != 1 or persisted_matches[0] != active_report:
                raise InterventionError(
                    f"AdLift report content differs from persisted report {active_report.report_id!r} v{active_report.report_version}"
                )
            active_report = persisted_matches[0]

        active_workflow._require_adlift_store_report(existing, active_report)
        effective_idem_key = (
            idempotency_key
            or f"adlift:{active_report.campaign_id}:{active_report.report_id}:v{active_report.report_version}:{intervention_id}"
        )
        eval_time = now or active_report.generated_at
        if existing.status in {InterventionStatus.COMPLETED, InterventionStatus.CLOSED}:
            bound_tenant = active_workflow._resolve_bound_tenant(existing)
            if tenant_id is not None and bound_tenant is not None and tenant_id != bound_tenant:
                raise InterventionError(
                    f"cross-tenant writeback rejected: expected {bound_tenant!r}, got {tenant_id!r}"
                )
            if (
                tenant_id is not None
                and existing.outcome is not None
                and existing.outcome.tenant_id is not None
                and existing.outcome.tenant_id != tenant_id
            ):
                raise InterventionError(
                    f"cross-tenant writeback rejected: expected {existing.outcome.tenant_id!r}, got {tenant_id!r}"
                )
            if expected_policy_version is not None and expected_policy_version != existing.policy_version:
                raise InterventionError(
                    f"version drift detected: policy_version {expected_policy_version!r} != {existing.policy_version!r}"
                )
            if existing.outcome is None:
                raise InterventionError(
                    f"cannot write back to {existing.status.value} intervention without outcome"
                )
            if expected_action_version is not None and existing.outcome.action_version != expected_action_version:
                raise InterventionError(
                    f"version drift detected: action_version {existing.outcome.action_version!r} != {expected_action_version!r}"
                )
            if expected_dataset_version is not None and existing.outcome.dataset_version != expected_dataset_version:
                raise InterventionError(
                    f"version drift detected: dataset_version {existing.outcome.dataset_version!r} != {expected_dataset_version!r}"
                )
            if expected_snapshot_ids is not None:
                expected_snaps = {str(s).strip() for s in expected_snapshot_ids if str(s).strip()}
                if set(existing.outcome.source_snapshot_ids) != expected_snaps:
                    raise InterventionError("version drift detected: source_snapshot_ids mismatch")
            if (
                existing.outcome.idempotency_key == effective_idem_key
                and existing.outcome.report_id == active_report.report_id
                and existing.outcome.report_version == active_report.report_version
                and existing.effect is not None
            ):
                return AdLiftWritebackOutcome(
                    campaign_id=active_report.campaign_id,
                    report_id=active_report.report_id,
                    report_version=active_report.report_version,
                    intervention_id=existing.intervention_id,
                    store_id=existing.store_id,
                    status=existing.status.value,
                    observation_mature=existing.effect.observation_mature,
                    outcome_qualified=existing.effect.outcome_qualified,
                    disqualification_reasons=existing.effect.disqualification_reasons,
                    calculation_version=existing.effect.calculation_version,
                    source_snapshot_ids=existing.effect.source_snapshot_ids,
                    audit_event_id=existing.effect.audit_event_id,
                    replayed=True,
                    external_delivery_executed=False,
                )
            raise InterventionError(
                f"cannot write back AdLift report to intervention in status {existing.status.value}"
            )

        # The analysis receipt may already have collected this exact report. Keep
        # its stored confounders; a later caller's additions belong to evaluation.
        collected = existing.outcome
        already_collected = collected is not None and collected.idempotency_key == effective_idem_key
        updated = active_workflow.collect_adlift_outcome(
            intervention_id,
            report=active_report,
            actor=actor,
            dataset_version=dataset_version,
            action_version=action_version,
            extra_confounders=collected.confounders if already_collected else extra_confounders,
            expected_policy_version=expected_policy_version,
            expected_action_version=expected_action_version,
            expected_dataset_version=expected_dataset_version,
            expected_snapshot_ids=expected_snapshot_ids,
            tenant_id=tenant_id,
            idempotency_key=effective_idem_key,
            correlation_id=correlation_id,
        )
        if not evaluate:
            return AdLiftWritebackOutcome(
                campaign_id=active_report.campaign_id,
                report_id=active_report.report_id,
                report_version=active_report.report_version,
                intervention_id=updated.intervention_id,
                store_id=updated.store_id,
                status=updated.status.value,
                observation_mature=(
                    updated.observation_window.is_mature(now=min(eval_time, datetime.now(UTC)))
                    if updated.observation_window
                    else False
                ),
                outcome_qualified=False,
                disqualification_reasons=(),
                calculation_version=(
                    updated.outcome.calculation_version
                    if updated.outcome
                    else CALCULATION_VERSION
                ),
                source_snapshot_ids=(
                    updated.outcome.source_snapshot_ids if updated.outcome else ()
                ),
                audit_event_id="",
                replayed=False,
                external_delivery_executed=False,
            )

        eval_outcome = active_workflow.evaluate_effect(
            intervention_id,
            actor=actor,
            now=eval_time,
            replicated=replicated,
            correlation_id=correlation_id,
            tenant_id=tenant_id,
            extra_confounders=extra_confounders,
            expected_policy_version=expected_policy_version,
            expected_action_version=expected_action_version,
            expected_dataset_version=expected_dataset_version,
        )
        return AdLiftWritebackOutcome(
            campaign_id=active_report.campaign_id,
            report_id=active_report.report_id,
            report_version=active_report.report_version,
            intervention_id=eval_outcome.intervention.intervention_id,
            store_id=eval_outcome.intervention.store_id,
            status=eval_outcome.intervention.status.value,
            observation_mature=eval_outcome.effect.observation_mature,
            outcome_qualified=eval_outcome.effect.outcome_qualified,
            disqualification_reasons=eval_outcome.effect.disqualification_reasons,
            calculation_version=eval_outcome.effect.calculation_version,
            source_snapshot_ids=eval_outcome.effect.source_snapshot_ids,
            audit_event_id=eval_outcome.audit_event_id,
            replayed=False,
            external_delivery_executed=False,
        )


__all__ = ["AdLiftResult", "AdLiftService", "AdLiftWritebackOutcome"]
