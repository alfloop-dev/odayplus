from __future__ import annotations

import argparse
import gzip
import json
import math
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import numpy as np

from models.shared_ml import (
    ArtifactKind,
    ArtifactRecord,
    MetricThreshold,
    ModelAlias,
    ModelCard,
    ModelCardApproval,
    ModelRiskLevel,
    ModelStage,
    ModelVersion,
    ValidationRuleFailure,
    ValidationRun,
    ValidationStatus,
    compute_content_digest,
)
from models.shared_ml.backtest import evaluate_backtest_run
from models.shared_ml.oss_estimators import (
    EstimatorTrainingResult,
    _finite_sample_quantile,
    train_oss_estimator,
)
from models.shared_ml.validation import effective_thresholds
from modules.avm.domain.deal_outcome import DealOutcome
from modules.avm.infrastructure import LifelinesLiquiditySurvivalAdapter
from modules.forecastops.model_contract import FORECASTOPS_HORIZON_WEEKS
from modules.learninghub import (
    BacktestReceipt,
    DatasetQualityAdmissionError,
    LearningHubService,
    MlflowRegistryAdapter,
    ModelReleaseDecision,
    ModelReleaseSaga,
    ReleaseSagaState,
    ReleaseType,
)
from pipelines.features import FeaturePipelineRunner
from pipelines.training import TrainingPipelineRunner
from shared.governance import (
    MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
    MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID,
    DecisionPolicy,
    DecisionPolicyRepository,
    resolve_policy,
)
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.decision_policy import SqlDecisionPolicyRepository
from shared.infrastructure.persistence.postgresql import (
    PostgresDocumentStore,
    PostgresEngine,
)
from shared.infrastructure.persistence.repositories import DurableLearningHubRepository

from .contracts import (
    MODEL_SPECS,
    DataBounds,
    ModelKind,
    ModelSpec,
    ModelTrainingConfigurationError,
    ProductionTrainingSettings,
    require_approval_document,
)
from .forecast_training import ForecastHorizonContractError, expand_forecast_horizon_rows
from .storage import (
    GcsArtifactStore,
    LoadedModelReadyRows,
    ModelReadyDataError,
    ModelReadySource,
    PostgresModelReadySource,
)

_BLOCKED_SOURCE_MARKERS = ("mock", "fixture", "synthetic", "seed")
# What the operator declares the training rows to be. It is never inferred, and
# the upper-case form is the label recorded with everything a run produces.
_DATA_ORIGINS = ("real", "simulated")
_SIMULATED_LIMITATION = (
    "SIMULATED: trained and validated only on simulated data; "
    "the results are not evidence of performance on real data"
)
_RELEASE_TYPES = {
    "shadow": ReleaseType.SHADOW,
    "canary": ReleaseType.CANARY,
    "full": ReleaseType.FULL,
    "rollback": ReleaseType.ROLLBACK,
}


@dataclass(frozen=True)
class PreparedRow:
    mapping: Mapping[str, Any]
    temporal_value: datetime
    segment_value: str
    deal_outcome: DealOutcome | None = None
    label_maturity_time: datetime | None = None


@dataclass(frozen=True)
class TemporalValidationReport:
    passed: bool
    model_name: str
    algorithm: str
    training_rows: int
    holdout_rows: int
    cutoff: str
    metrics: Mapping[str, float | None]
    baseline_metrics: Mapping[str, float | None]
    segments: tuple[Mapping[str, Any], ...]
    failed_rules: tuple[str, ...]
    baseline_name: str = "temporal_training_mean"
    evaluation_evidence: Mapping[str, Any] = field(default_factory=dict)
    comparison: Mapping[str, Any] = field(default_factory=dict)
    excluded_segments: tuple[Mapping[str, Any], ...] = ()
    horizons: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _json_safe_copy(
            {
                "passed": self.passed,
                "model_name": self.model_name,
                "algorithm": self.algorithm,
                "training_rows": self.training_rows,
                "holdout_rows": self.holdout_rows,
                "cutoff": self.cutoff,
                "baseline_name": self.baseline_name,
                "metrics": dict(self.metrics),
                "baseline_metrics": dict(self.baseline_metrics),
                "evaluation_evidence": dict(self.evaluation_evidence),
                "comparison": dict(self.comparison),
                "segments": [dict(segment) for segment in self.segments],
                "excluded_segments": [dict(segment) for segment in self.excluded_segments],
                "horizons": [dict(horizon) for horizon in self.horizons],
                "failed_rules": list(self.failed_rules),
            }
        )


@dataclass(frozen=True)
class TrainingReleaseResult:
    model_name: str
    version: str
    data_origin: str
    dataset_snapshot_id: str
    model_artifact_uri: str
    model_artifact_sha256: str
    validation_run_id: str
    mlflow_run_id: str
    temporal_validation: TemporalValidationReport
    backtest_receipt_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "registered-dev-candidate",
            "model_name": self.model_name,
            "version": self.version,
            "data_origin": self.data_origin,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "model_artifact_uri": self.model_artifact_uri,
            "model_artifact_sha256": self.model_artifact_sha256,
            "validation_run_id": self.validation_run_id,
            "mlflow_run_id": self.mlflow_run_id,
            "backtest_receipt_id": self.backtest_receipt_id,
            "temporal_validation": self.temporal_validation.to_dict(),
        }


@dataclass
class _TrainingAttempt:
    """One training run of a version and the evidence it has produced so far."""

    spec: ModelSpec
    version: str
    data_origin: str
    snapshot_id: str
    decision_policy: DecisionPolicy
    code_version: str
    previous_receipt_id: str | None
    sample_quality: Mapping[str, Any]
    temporal: TemporalValidationReport | None = None
    temporal_record: ArtifactRecord | None = None
    # The gate that fails, and how it is described, if the run stops here.
    rule_name: str = "backtest:temporal_validation"
    failure: str = "temporal validation could not be evaluated"
    rejected: bool = False


class _UnreleasedVersionService:
    """The Learning Hub as the training pipeline may use it for one candidate.

    The pipeline records this version's receipt itself. That write runs the same
    unreleased check, under the same model writer guard, as the receipts this
    module records, so a release completed while the pipeline trains keeps the
    evidence it was approved on.
    """

    def __init__(
        self,
        service: LearningHubService,
        assert_version_unreleased: Callable[[str, str], None],
    ) -> None:
        self._service = service
        self._assert_version_unreleased = assert_version_unreleased

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service, name)

    def evaluate_backtest(
        self, *, model_name: str, model_version: str, **evaluation: Any
    ) -> BacktestReceipt:
        with self._service.repository.release_recovery_guard(model_name):
            self._assert_version_unreleased(model_name, model_version)
            return self._service.evaluate_backtest(
                model_name=model_name, model_version=model_version, **evaluation
            )


class RegressionTrainer(Protocol):
    def __call__(
        self,
        *,
        algorithm: str,
        feature_rows: Sequence[Mapping[str, Any]],
        labels: Sequence[float],
        feature_names: Sequence[str],
        backtest_groups: Sequence[str] | None = None,
    ) -> EstimatorTrainingResult: ...


class BoundedModelTrainingRelease:
    def __init__(
        self,
        *,
        source: ModelReadySource,
        service: LearningHubService,
        artifact_store: GcsArtifactStore,
        git_sha: str,
        actor: str,
        regression_trainer: RegressionTrainer = train_oss_estimator,
        decision_policy_repository: DecisionPolicyRepository | None = None,
        decision_policy: DecisionPolicy | None = None,
        decision_policy_tenant_id: str = MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID,
    ) -> None:
        if decision_policy is not None and decision_policy_repository is not None:
            raise ModelTrainingConfigurationError(
                "provide either decision_policy or decision_policy_repository, not both"
            )
        if decision_policy is not None and decision_policy.policy_kind != MODEL_PERFORMANCE_DRIFT_POLICY_KIND:
            raise ModelTrainingConfigurationError(
                f"decision policy must be {MODEL_PERFORMANCE_DRIFT_POLICY_KIND}"
            )
        self.source = source
        self.service = service
        self.artifact_store = artifact_store
        self.git_sha = git_sha
        self.actor = actor
        self.regression_trainer = regression_trainer
        self.decision_policy_repository = decision_policy_repository
        self.decision_policy = decision_policy
        self.decision_policy_tenant_id = decision_policy_tenant_id

    def inventory(self, spec: ModelSpec) -> dict[str, Any]:
        inventory = self.source.inventory(spec)
        return {
            **inventory.to_dict(),
            "model_name": spec.model_name,
            "model_kind": spec.kind.value,
            "algorithm": spec.algorithm,
            "required_label": spec.label_column,
            "minimum_rows": spec.minimum_rows,
            "minimum_rows_satisfied": inventory.labeled_row_count >= spec.minimum_rows,
            "split_minimum_rows": {
                "train": max(2, int(spec.minimum_rows * 0.60)),
                "validation": max(1, int(spec.minimum_rows * 0.20)),
                "test": max(1, spec.minimum_rows - int(spec.minimum_rows * 0.80)),
            },
            "trainable": (
                inventory.ready
                and (inventory.quality_measured_row_count or 0) >= spec.minimum_rows
            ),
        }

    def train(
        self,
        *,
        spec: ModelSpec,
        version: str,
        bounds: DataBounds,
        data_origin: str,
    ) -> TrainingReleaseResult:
        if data_origin not in _DATA_ORIGINS:
            raise ModelTrainingConfigurationError(
                f"data_origin must be one of {', '.join(_DATA_ORIGINS)}; got {data_origin!r}"
            )
        if not version.strip():
            raise ModelTrainingConfigurationError("model version is required")
        decision_policy = self._resolve_performance_policy()
        self._assert_version_unreleased(spec.model_name, version)
        previous = self.service.repository.get_backtest_receipt(spec.model_name, version)
        attempt = _TrainingAttempt(
            spec=spec,
            version=version,
            data_origin=data_origin.upper(),
            # No dataset exists yet. Never attribute a failed load to the old
            # candidate's approved snapshot or fabricate a registered snapshot.
            snapshot_id=f"unmaterialized-{uuid4()}",
            decision_policy=decision_policy,
            code_version=self.git_sha or "unversioned-dev",
            previous_receipt_id=previous.receipt_id if previous else None,
            sample_quality=_sample_quality_evidence(()),
            rule_name="backtest:dataset_preparation",
            failure="dataset preparation failed",
        )
        try:
            loaded = self.source.load(spec, bounds)
            attempt.sample_quality = _sample_quality_evidence(loaded.rows)
            attempt.snapshot_id = _content_snapshot_id(_snapshot_payload(loaded.rows))
            prepared = prepare_model_rows(spec, loaded)
            snapshot_rows = [row.mapping for row in prepared]
            snapshot_payload = _snapshot_payload(snapshot_rows)
            # Bind even a rejected admission to its exact attempted content.
            attempt.snapshot_id = _content_snapshot_id(snapshot_payload)
            self.service.register_dataset_snapshot(
                snapshot_rows,
                dataset_snapshot_id=attempt.snapshot_id,
                require_training_eligible=True,
            )
            attempt.rule_name = "backtest:temporal_validation"
            attempt.failure = "temporal validation could not be evaluated"
            return self._train_candidate(
                attempt,
                loaded=loaded,
                prepared=prepared,
                bounds=bounds,
                snapshot_payload=snapshot_payload,
            )
        except Exception as exc:
            # A run that stops anywhere leaves this version unvalidated, so the
            # receipt of an earlier run must not stay in force.
            if attempt.rejected:
                raise
            # Before scoring, a ModelReadyDataError already states the data
            # problem. Afterwards the artifact store raises it as well.
            explained = attempt.temporal is None and isinstance(
                exc, (ModelReadyDataError, DatasetQualityAdmissionError)
            )
            rejection = self._record_rejection(
                attempt,
                str(exc)
                if explained
                else f"{spec.key}: {attempt.failure}: {type(exc).__name__}: {exc}",
            )
            if explained:
                raise
            raise ModelReadyDataError(
                "; ".join(failure.message for failure in rejection.failed_rules)
            ) from exc

    def _train_candidate(
        self,
        attempt: _TrainingAttempt,
        *,
        loaded: LoadedModelReadyRows,
        prepared: Sequence[PreparedRow],
        bounds: DataBounds,
        snapshot_payload: bytes,
    ) -> TrainingReleaseResult:
        spec, version, snapshot_id = attempt.spec, attempt.version, attempt.snapshot_id
        if len(prepared) < spec.minimum_rows:
            raise ModelReadyDataError(
                f"{spec.key}: {len(prepared)} clean rows are below minimum {spec.minimum_rows}"
            )
        temporal = _apply_performance_policy(
            spec,
            self._temporal_validation(spec, prepared),
            attempt.decision_policy,
            version=version,
            snapshot_id=snapshot_id,
            code_version=attempt.code_version,
        )
        attempt.temporal = temporal
        attempt.rule_name = "backtest:evidence_storage"
        attempt.failure = "training evidence could not be stored"
        attempt.temporal_record = self.artifact_store.put_artifact(
            model_name=spec.model_name,
            version=version,
            kind="temporal_validation",
            data=_canonical_json(temporal.to_dict()),
            content_type="application/json",
            metadata={
                "dataset_snapshot_id": snapshot_id,
                "query_sha256": loaded.query_sha256,
            },
        )
        if not temporal.passed:
            self._record_rejection(attempt)
            raise ModelReadyDataError(
                f"{spec.key}: temporal validation failed: " + "; ".join(temporal.failed_rules)
            )

        snapshot_record = self.artifact_store.put_artifact(
            model_name=spec.model_name,
            version=version,
            kind="dataset_snapshot",
            data=gzip.compress(snapshot_payload, compresslevel=9, mtime=0),
            content_type="application/gzip",
            metadata={
                "dataset_snapshot_id": snapshot_id,
                "source_relation": loaded.relation,
                "query_sha256": loaded.query_sha256,
                "bounds_start": bounds.start.isoformat(),
                "bounds_end": bounds.end.isoformat(),
                "row_count": len(prepared),
                "data_origin": attempt.data_origin,
            },
        )
        feature = FeaturePipelineRunner(
            repository=self.service.repository,
            artifact_store=self.artifact_store,
        ).run(
            model_name=spec.model_name,
            dataset_snapshot_id=snapshot_id,
            feature_schema_version=spec.feature_schema_version,
            feature_set_id=spec.feature_set_id,
            actor=self.actor,
            run_id=f"feature-{spec.model_name}-{version}-{snapshot_id}",
        )
        # Stop before the expensive fit; every later write checks again.
        self._assert_version_unreleased(spec.model_name, version)
        attempt.rule_name = "backtest:full_dataset_training"
        attempt.failure = "full-dataset training failed"
        if spec.kind is ModelKind.REGRESSION:
            return self._train_regression_candidate(
                attempt,
                feature=feature,
                temporal=temporal,
                temporal_record=attempt.temporal_record,
                snapshot_artifact_sha256=snapshot_record.content_digest,
            )
        return self._train_survival_candidate(
            attempt,
            prepared=prepared,
            feature=feature,
            temporal=temporal,
            temporal_record=attempt.temporal_record,
            snapshot_artifact_sha256=snapshot_record.content_digest,
        )

    def _assert_version_unreleased(self, model_name: str, version: str) -> None:
        """Refuse to retrain a version that a release has ever put in service.

        Its data set, receipt and card are what the release was approved on and
        what a rollback returns to. A release in flight counts as well; only one
        that was fully compensated leaves the version an unreleased candidate.
        """
        repository = self.service.repository
        registered = repository.get_model_version(model_name, version)
        released = (
            (registered is not None and registered.stage is not ModelStage.DEV)
            or any(
                current is not None and current.version == version
                for current in (repository.get_alias(model_name, alias) for alias in ModelAlias)
            )
            or any(
                snapshot.version == version
                for saga in repository.list_release_sagas(model_name)
                if saga.state is not ReleaseSagaState.COMPENSATED
                for snapshot in saga.version_snapshots
            )
        )
        if released:
            raise ModelTrainingConfigurationError(
                f"{model_name}:{version} is already released; its approved data set and "
                "backtest receipt are immutable, so train a new version instead"
            )

    def _register_receipt(self, receipt: BacktestReceipt) -> BacktestReceipt:
        """Replace the version's receipt unless it was released in the meantime."""
        with self.service.repository.release_recovery_guard(receipt.model_name):
            self._assert_version_unreleased(receipt.model_name, receipt.model_version)
            return self.service.register_backtest_receipt(receipt)

    def _register_candidate(
        self, model_version: ModelVersion, card: ModelCard, validation: ValidationRun
    ) -> ModelVersion:
        """Replace the candidate unless it was released in the meantime."""
        with self.service.registration_guard(model_version.model_name):
            self._assert_version_unreleased(model_version.model_name, model_version.version)
            return self.service.register_model_version(
                model_version=model_version,
                model_card=card,
                validation_run=validation,
            )

    def _record_rejection(
        self, attempt: _TrainingAttempt, interruption: str | None = None
    ) -> BacktestReceipt:
        """Persist why a version was rejected as its current backtest receipt.

        The release gate reads the latest receipt of a version, so an earlier
        passing receipt can no longer admit a version that was retrained and
        rejected. Metrics stay empty when validation stopped before scoring, and
        the temporal report is cited only once its upload was verified.
        """
        temporal, temporal_record = attempt.temporal, attempt.temporal_record
        # An interrupted pipeline may already have rejected its own score.
        pipeline_receipt = self.service.repository.get_backtest_receipt(
            attempt.spec.model_name, attempt.version
        )
        if (
            pipeline_receipt is not None
            and pipeline_receipt.receipt_id == attempt.previous_receipt_id
        ):
            pipeline_receipt = None
        receipt = self._register_receipt(
            BacktestReceipt(
                receipt_id=f"backtest-{uuid4()}",
                model_name=attempt.spec.model_name,
                model_version=attempt.version,
                dataset_snapshot_id=attempt.snapshot_id,
                code_version=attempt.code_version,
                decision_policy_version_id=attempt.decision_policy.policy_version_id,
                status=ValidationStatus.FAILED,
                metrics=_numeric_metrics(temporal.metrics) if temporal else {},
                baseline_metrics=_numeric_metrics(temporal.baseline_metrics) if temporal else {},
                thresholds=tuple(
                    effective_thresholds(
                        _performance_thresholds(attempt.spec),
                        attempt.decision_policy,
                        model_name=attempt.spec.model_name,
                    )
                ),
                failed_rules=(
                    *(
                        ValidationRuleFailure(
                            rule_name="backtest:temporal_validation",
                            severity=ValidationStatus.FAILED,
                            message=reason,
                        )
                        for reason in (temporal.failed_rules if temporal else ())
                    ),
                    *(pipeline_receipt.failed_rules if pipeline_receipt else ()),
                    *(
                        (
                            ValidationRuleFailure(
                                rule_name=attempt.rule_name,
                                severity=ValidationStatus.FAILED,
                                message=interruption,
                            ),
                        )
                        if interruption
                        else ()
                    ),
                ),
                horizon_metrics=_horizon_receipt_metrics(temporal) if temporal else {},
                calibration_summary={
                    "metrics_basis": "temporal_holdout" if temporal else "not_evaluated",
                    "sample_quality": dict(attempt.sample_quality),
                    "data_origin": attempt.data_origin,
                    **(
                        {"temporal_validation": _temporal_receipt_evidence(temporal)}
                        if temporal
                        else {}
                    ),
                    **(
                        {"pipeline_receipt_id": pipeline_receipt.receipt_id}
                        if pipeline_receipt
                        else {}
                    ),
                },
                requested_by=self.actor,
                report_artifact_uri=temporal_record.uri if temporal_record else None,
                report_sha256=temporal_record.content_digest if temporal_record else None,
            )
        )
        attempt.rejected = True
        return receipt

    def _record_full_dataset_evaluation(
        self,
        attempt: _TrainingAttempt,
        *,
        validation: ValidationRun,
        calibration_summary: Mapping[str, Any],
        run_id: str,
    ) -> BacktestReceipt:
        """Record the receipt the release gate reads, then refuse a failed one.

        The approved gate inputs are stored with the temporal holdout, horizon
        and cohort evidence, so accepted and rejected candidates both trace to
        every evaluation that ran.
        """
        temporal, temporal_record = attempt.temporal, attempt.temporal_record
        receipt = evaluate_backtest_run(
            model_name=attempt.spec.model_name,
            model_version=attempt.version,
            dataset_snapshot_id=attempt.snapshot_id,
            code_version=attempt.code_version,
            metrics=validation.metrics,
            baseline_metrics=validation.baseline_metrics,
            thresholds=_performance_thresholds(attempt.spec),
            decision_policy=attempt.decision_policy,
            horizon_metrics=_horizon_receipt_metrics(temporal),
            calibration_summary={
                **calibration_summary,
                "sample_quality": dict(attempt.sample_quality),
                "data_origin": attempt.data_origin,
                "temporal_validation": _temporal_receipt_evidence(temporal),
            },
            requested_by=self.actor,
            report_artifact_uri=temporal_record.uri,
            report_sha256=temporal_record.content_digest,
        )
        if not validation.passed:
            # Validation also covers rules the backtest gate does not evaluate.
            known = {failure.message for failure in receipt.failed_rules}
            receipt = replace(
                receipt,
                status=ValidationStatus.FAILED,
                failed_rules=(
                    *receipt.failed_rules,
                    *(rule for rule in validation.failed_rules if rule.message not in known),
                ),
            )
        receipt = self._register_receipt(receipt)
        attempt.rejected = not receipt.passed
        attempt.rule_name = "backtest:candidate_registration"
        attempt.failure = "candidate could not be registered"
        self._put_backtest_report(receipt, run_id=run_id)
        if not receipt.passed:
            raise ModelReadyDataError(
                f"{attempt.spec.key}: full-dataset validation failed: "
                + "; ".join(failure.message for failure in receipt.failed_rules)
            )
        return receipt

    def _put_backtest_report(self, receipt: BacktestReceipt, *, run_id: str) -> None:
        self.artifact_store.put_artifact(
            model_name=receipt.model_name,
            version=receipt.model_version,
            kind=ArtifactKind.BACKTEST_REPORT,
            data=_canonical_json(
                {
                    "artifact_type": "backtest_report",
                    "backtest_receipt": receipt.to_dict(),
                }
            ),
            content_type="application/json",
            metadata={
                "backtest_receipt_id": receipt.receipt_id,
                "dataset_snapshot_id": receipt.dataset_snapshot_id,
                "run_id": run_id,
            },
        )

    def _resolve_performance_policy(self) -> DecisionPolicy:
        if self.decision_policy is not None:
            return self.decision_policy
        if self.decision_policy_repository is None:
            raise ModelTrainingConfigurationError(
                "production model training requires a model performance decision policy repository"
            )
        return resolve_policy(
            self.decision_policy_repository,
            policy_kind=MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
            tenant_id=self.decision_policy_tenant_id,
            at=datetime.now(UTC),
        )

    def promote(
        self,
        *,
        spec: ModelSpec,
        version: str,
        approval_payload: dict[str, object],
        rollback_target: str | None,
    ) -> dict[str, Any]:
        if not spec.production_release_enabled:
            reason = (
                spec.production_block_reason
                or "PRODUCTION_RELEASE_NOT_ENABLED"
            )
            raise ModelTrainingConfigurationError(
                f"{spec.key} production release is BLOCKED: {reason}; "
                "training and backtest artifacts may not receive release aliases"
            )
        approval = require_approval_document(
            approval_payload,
            model_name=spec.model_name,
            version=version,
            requested_by=self.actor,
        )
        release_name = approval["release_type"].lower()
        release_type = _RELEASE_TYPES[release_name]
        if release_type in {ReleaseType.FULL, ReleaseType.CANARY} and not rollback_target:
            raise ModelTrainingConfigurationError(
                "CANARY/FULL release requires an existing approved rollback target"
            )
        approval_bytes = _canonical_json(approval_payload)
        idempotency_key = _promotion_idempotency_key(
            model_name=spec.model_name,
            version=version,
            approval_id=approval["approval_id"],
        )
        # A lost-response retry must return the durable decision of the saga this
        # approval already created. The saga is resolved before the current
        # release revision is recomputed: after a committed release the revision
        # has advanced, so a recomputed expected_release_revision would change
        # the request fingerprint and turn a legitimate replay into a conflict.
        existing_saga = self.service.repository.get_release_saga_by_idempotency(
            spec.model_name,
            idempotency_key,
        )
        if existing_saga is not None:
            return self._replay_promotion(
                saga=existing_saga,
                spec=spec,
                version=version,
                approval=approval,
                approval_bytes=approval_bytes,
                rollback_target=rollback_target,
            )
        model_version = self.service.repository.get_model_version(spec.model_name, version)
        model_card = self.service.repository.get_model_card(spec.model_name, version)
        if model_version is None or model_card is None:
            raise ModelTrainingConfigurationError(
                f"registered candidate {spec.model_name}:{version} is unavailable"
            )
        validation = self.service.repository.get_validation_run(model_card.validation_run_id)
        if validation is None or not validation.passed:
            raise ModelTrainingConfigurationError(
                "promotion requires a persisted passing validation run"
            )
        self.service._assert_validation_binding(
            model_version=model_version,
            model_card=model_card,
            validation_run=validation,
        )
        if release_type in {ReleaseType.FULL, ReleaseType.CANARY} or (
            release_type is ReleaseType.SHADOW
            and self.service.repository.get_backtest_receipt(spec.model_name, version) is not None
        ):
            self.service._assert_backtest_gate(
                model_version=model_version,
                model_card=model_card,
                validation_run=validation,
                release_type=release_type,
            )
        model_artifact_sha256 = str(model_version.monitoring_config.get("artifact_sha256") or "")
        if not model_artifact_sha256 or not self.artifact_store.verify_uri(
            model_version.artifact_uri,
            model_artifact_sha256,
        ):
            raise ModelTrainingConfigurationError(
                "promotion requires a verified immutable GCS model artifact"
            )
        approved_at = datetime.fromisoformat(approval["approved_at"].replace("Z", "+00:00"))
        approval_entry = ModelCardApproval(
            approver=approval["approver"],
            role=approval["role"],
            decision="approved",
            approved_at=approved_at,
        )
        approved_card = replace(
            model_card,
            approvals=tuple(model_card.approvals) + (approval_entry,),
        )
        approval_record = self.artifact_store.put_artifact(
            model_name=spec.model_name,
            version=version,
            kind="release_approval",
            data=approval_bytes,
            content_type="application/json",
            metadata={"approval_id": approval["approval_id"]},
        )
        approved_version = model_version.with_approval(
            approval["approver"],
            approved_at,
        )._replace(
            monitoring_config={
                **dict(model_version.monitoring_config),
                "release_approval_sha256": approval_record.content_digest,
            }
        )
        self.service.register_model_version(
            model_version=approved_version,
            model_card=approved_card,
            validation_run=validation,
        )
        expected_release_revision = self.service.repository.get_release_revision(
            spec.model_name
        )
        decision = self.service.request_release(
            model_name=spec.model_name,
            version=version,
            release_type=release_type,
            reason=approval["reason"],
            approval_id=approval["approval_id"],
            rollback_target=rollback_target,
            monitoring_window="48h",
            success_criteria=(
                "production registry alias resolves",
                "live inference smoke test passes",
                "outcome guardrails remain within approved thresholds",
            ),
            fail_criteria=(
                "artifact lineage mismatch",
                "live inference failure",
                "approved validation threshold breach",
            ),
            affected_modules=(spec.key,),
            requested_by=self.actor,
            approved_by=approval["approver"],
            correlation_id=approval["approval_id"],
            expected_release_revision=expected_release_revision,
            idempotency_key=idempotency_key,
            approval_sha256=approval_record.content_digest,
        )
        return {
            "status": "promoted",
            "replayed": False,
            "model_name": spec.model_name,
            "version": version,
            "release_type": release_type.value,
            "release_id": decision.release_id,
            "release_revision": decision.release_revision,
            "approval_id": approval["approval_id"],
            "approval_sha256": approval_record.content_digest,
            "rollback_target": rollback_target,
        }

    def _replay_promotion(
        self,
        *,
        saga: ModelReleaseSaga,
        spec: ModelSpec,
        version: str,
        approval: Mapping[str, Any],
        approval_bytes: bytes,
        rollback_target: str | None,
    ) -> dict[str, Any]:
        command = dict(saga.command)
        approval_sha256 = compute_content_digest(approval_bytes)
        expected_command_binding = {
            "model_name": spec.model_name,
            "version": version,
            "release_type": _RELEASE_TYPES[
                str(approval["release_type"]).lower()
            ].value,
            "reason": approval["reason"],
            "approval_id": approval["approval_id"],
            "rollback_target": rollback_target,
            "monitoring_window": "48h",
            "success_criteria": [
                "production registry alias resolves",
                "live inference smoke test passes",
                "outcome guardrails remain within approved thresholds",
            ],
            "fail_criteria": [
                "artifact lineage mismatch",
                "live inference failure",
                "approved validation threshold breach",
            ],
            "affected_modules": [spec.key],
            "requested_by": self.actor,
            "approved_by": approval["approver"],
            "correlation_id": approval["approval_id"],
            "approval_sha256": approval_sha256,
            "release_scope": "global",
        }
        if any(command.get(field) != value for field, value in expected_command_binding.items()):
            raise ModelTrainingConfigurationError(
                f"promotion idempotency key for {spec.model_name}:{version} is "
                "already bound to a different release command"
            )
        if saga.state is not ReleaseSagaState.COMPLETED:
            raise ModelTrainingConfigurationError(
                f"existing release {saga.release_id} for approval "
                f"{approval['approval_id']} is {saga.state.value}; operator "
                "recovery is required before the promotion can be retried"
            )
        decision = saga.decision
        if not isinstance(decision, ModelReleaseDecision):
            raise ModelTrainingConfigurationError(
                f"completed release {saga.release_id} has no durable decision receipt"
            )
        return {
            "status": "promoted",
            "replayed": True,
            "model_name": spec.model_name,
            "version": version,
            "release_type": decision.release_type.value,
            "release_id": decision.release_id,
            "release_revision": decision.release_revision,
            "approval_id": approval["approval_id"],
            "approval_sha256": approval_sha256,
            "rollback_target": decision.rollback_target,
        }

    def _train_regression_candidate(
        self,
        attempt: _TrainingAttempt,
        *,
        feature: Any,
        temporal: TemporalValidationReport,
        temporal_record: ArtifactRecord,
        snapshot_artifact_sha256: str,
    ) -> TrainingReleaseResult:
        spec, version, snapshot_id = attempt.spec, attempt.version, attempt.snapshot_id
        run_id = f"training-{spec.model_name}-{version}-{snapshot_id}"
        result = TrainingPipelineRunner(
            service=_UnreleasedVersionService(self.service, self._assert_version_unreleased),
            artifact_store=self.artifact_store,
        ).run(
            model_name=spec.model_name,
            model_version=version,
            feature_artifact=feature,
            label_name=spec.label_name,
            feature_schema_version=spec.feature_schema_version,
            label_version=spec.label_version,
            thresholds=_performance_thresholds(spec),
            # The pipeline labels these segments by this one column, so equal
            # store ids of two tenants share a row in ValidationRun.segment_metrics.
            # No gate reads it; the cohorts that are gated are in ``temporal``.
            segment_field=spec.segment_column,
            algorithm=spec.algorithm,
            backtest_group_fields=spec.backtest_group_columns,
            actor=self.actor,
            run_id=run_id,
            git_sha=self.git_sha,
            decision_policy=attempt.decision_policy,
        )
        # The pipeline receipt scores grouped out-of-fold predictions only.
        pipeline_receipt = result.backtest_receipt
        backtest_receipt = self._record_full_dataset_evaluation(
            attempt,
            validation=result.validation_run,
            calibration_summary={
                **dict(pipeline_receipt.calibration_summary),
                "metrics_basis": "grouped_out_of_fold_backtest",
                "pipeline_receipt_id": pipeline_receipt.receipt_id,
                "model_artifact_sha256": result.model_artifact.content_digest,
            },
            run_id=run_id,
        )
        metrics = {
            **dict(result.model_version.metrics),
            **{
                f"temporal_{name}": value
                for name, value in _numeric_metrics(temporal.metrics).items()
            },
        }
        model_version = result.model_version._replace(
            metrics=metrics,
            stage=ModelStage.DEV,
            monitoring_config={
                "data_origin": attempt.data_origin,
                "artifact_sha256": result.model_artifact.content_digest,
                "dataset_snapshot_sha256": snapshot_artifact_sha256,
                "temporal_validation_sha256": temporal_record.content_digest,
                "temporal_validation_required": True,
                "segment_validation_required": True,
                "output_transform": dict(spec.output_transform),
            },
        )
        card = _model_card(
            spec=spec,
            version=version,
            data_origin=attempt.data_origin,
            dataset_snapshot_id=snapshot_id,
            validation_run_id=result.validation_run.validation_run_id,
            temporal=temporal,
            metrics=metrics,
            bounds=(self.service.repository.get_dataset_snapshot(snapshot_id).time_range),
        )
        registered = self._register_candidate(model_version, card, result.validation_run)
        return TrainingReleaseResult(
            model_name=registered.model_name,
            version=registered.version,
            data_origin=attempt.data_origin,
            dataset_snapshot_id=registered.dataset_snapshot_id,
            model_artifact_uri=registered.artifact_uri,
            model_artifact_sha256=result.model_artifact.content_digest,
            validation_run_id=result.validation_run.validation_run_id,
            mlflow_run_id=registered.run_id or run_id,
            temporal_validation=temporal,
            backtest_receipt_id=backtest_receipt.receipt_id,
        )

    def _train_survival_candidate(
        self,
        attempt: _TrainingAttempt,
        *,
        prepared: Sequence[PreparedRow],
        feature: Any,
        temporal: TemporalValidationReport,
        temporal_record: ArtifactRecord,
        snapshot_artifact_sha256: str,
    ) -> TrainingReleaseResult:
        spec, version, snapshot_id = attempt.spec, attempt.version, attempt.snapshot_id
        survival_rows = [
            _liquidity_training_record(row, spec)
            for row in prepared
        ]
        adapter = LifelinesLiquiditySurvivalAdapter(model_version=version).fit(survival_rows)
        model_record = self.artifact_store.put_artifact(
            model_name=spec.model_name,
            version=version,
            kind=ArtifactKind.MODEL,
            data=adapter.serialize_artifact().encode(),
            content_type="application/vnd.oday.lifelines-coxph+json",
            metadata={
                "dataset_snapshot_id": snapshot_id,
                "feature_artifact_id": feature.artifact_id,
                "engine": "lifelines.CoxPHFitter",
                **adapter.training_metadata,
            },
        )
        metrics = _numeric_metrics(temporal.metrics)
        baseline_metrics = _numeric_metrics(temporal.baseline_metrics)
        validation = self.service.validate_candidate(
            model_name=spec.model_name,
            model_version=version,
            dataset_snapshot_id=snapshot_id,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            thresholds=_performance_thresholds(spec),
            min_training_records=spec.minimum_rows,
            calibration_summary={"temporal_validation": True},
            decision_policy=attempt.decision_policy,
        )
        validation_record = self.artifact_store.put_artifact(
            model_name=spec.model_name,
            version=version,
            kind=ArtifactKind.VALIDATION_REPORT,
            data=_canonical_json(validation.to_dict()),
            content_type="application/json",
            metadata={"validation_run_id": validation.validation_run_id},
        )
        run_id = f"training-{spec.model_name}-{version}-{snapshot_id}"
        backtest_receipt = self._record_full_dataset_evaluation(
            attempt,
            validation=validation,
            calibration_summary={
                "metrics_basis": "temporal_holdout",
                "model_artifact_sha256": model_record.content_digest,
            },
            run_id=run_id,
        )
        model_version = ModelVersion(
            model_name=spec.model_name,
            version=version,
            artifact_uri=model_record.uri,
            dataset_snapshot_id=snapshot_id,
            feature_schema_version=spec.feature_schema_version,
            label_version=spec.label_version,
            metrics=metrics,
            stage=ModelStage.DEV,
            run_id=run_id,
            git_sha=self.git_sha,
            monitoring_config={
                "data_origin": attempt.data_origin,
                "artifact_sha256": model_record.content_digest,
                "dataset_snapshot_sha256": snapshot_artifact_sha256,
                "temporal_validation_sha256": temporal_record.content_digest,
                "validation_report_sha256": validation_record.content_digest,
                "temporal_validation_required": True,
                "segment_validation_required": True,
                "output_transform": dict(spec.output_transform),
            },
        )
        card = _model_card(
            spec=spec,
            version=version,
            data_origin=attempt.data_origin,
            dataset_snapshot_id=snapshot_id,
            validation_run_id=validation.validation_run_id,
            temporal=temporal,
            metrics=metrics,
            bounds=(self.service.repository.get_dataset_snapshot(snapshot_id).time_range),
        )
        registered = self._register_candidate(model_version, card, validation)
        return TrainingReleaseResult(
            model_name=registered.model_name,
            version=registered.version,
            data_origin=attempt.data_origin,
            dataset_snapshot_id=registered.dataset_snapshot_id,
            model_artifact_uri=registered.artifact_uri,
            model_artifact_sha256=model_record.content_digest,
            validation_run_id=validation.validation_run_id,
            mlflow_run_id=registered.run_id or run_id,
            temporal_validation=temporal,
            backtest_receipt_id=backtest_receipt.receipt_id,
        )

    def _temporal_validation(
        self,
        spec: ModelSpec,
        prepared: Sequence[PreparedRow],
    ) -> TemporalValidationReport:
        training_rows, holdout_rows = _temporal_split(
            prepared,
            holdout_fraction=spec.holdout_fraction,
        )
        if spec.kind is ModelKind.SURVIVAL:
            return _validate_survival_temporally(
                spec,
                training_rows,
                holdout_rows,
            )
        return _validate_regression_temporally(
            spec,
            training_rows,
            holdout_rows,
            trainer=self.regression_trainer,
        )


@dataclass
class ProductionResources:
    engine: PostgresEngine
    application: BoundedModelTrainingRelease

    def close(self) -> None:
        self.engine.close()


def build_production_resources(
    settings: ProductionTrainingSettings,
) -> ProductionResources:
    engine = PostgresEngine(settings.database_url)
    document_store = PostgresDocumentStore(engine)
    repository = DurableLearningHubRepository(document_store)
    artifact_store = GcsArtifactStore.from_environment(settings.artifact_root)
    registry = MlflowRegistryAdapter(
        repository=repository,
        tracking_uri=settings.mlflow_tracking_uri,
        runtime_mode="production",
    )
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=DurableAuditLog(engine),
        artifact_store=artifact_store,
        runtime_mode="production",
    )
    policy_repository = SqlDecisionPolicyRepository(engine)
    return ProductionResources(
        engine=engine,
        application=BoundedModelTrainingRelease(
            source=PostgresModelReadySource(engine),
            service=service,
            artifact_store=artifact_store,
            git_sha=settings.git_sha,
            actor=settings.actor,
            decision_policy_repository=policy_repository,
        ),
    )


def prepare_model_rows(
    spec: ModelSpec,
    loaded: LoadedModelReadyRows,
) -> tuple[PreparedRow, ...]:
    prepared: list[PreparedRow] = []
    lineage_id = f"postgres:{loaded.relation}:sha256:{loaded.query_sha256}"
    rows: Sequence[Mapping[str, Any]] = loaded.rows
    if spec.key == "forecastops":
        # The model-ready view serves daily rows; the horizon contract trains on
        # leakage-safe horizon-average targets whose maturity is bounded by the
        # declared observation window.
        try:
            rows = expand_forecast_horizon_rows(rows)
        except ForecastHorizonContractError as exc:
            raise ModelReadyDataError(f"{spec.key}: {exc}") from exc
    for raw in rows:
        _reject_nonproduction_source_markers(raw)
        try:
            temporal_value = _timestamp(raw[spec.temporal_column])
            label = float(raw[spec.label_column])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelReadyDataError(
                f"{spec.key}: model-ready row has invalid temporal or label value"
            ) from exc
        if not math.isfinite(label):
            raise ModelReadyDataError(f"{spec.key}: label values must be finite")
        deal_outcome: DealOutcome | None = None
        if spec.kind is ModelKind.SURVIVAL:
            try:
                deal_outcome = DealOutcome.from_mapping(
                    {
                        "outcome_id": raw.get("outcome_id"),
                        "valuation_id": raw.get("valuation_id"),
                        "store_id": raw.get("store_id"),
                        "sold": raw.get(spec.event_column) if spec.event_column else None,
                        "settlement_price": raw.get("settlement_price"),
                        "settlement_date": raw.get("settlement_date"),
                        "duration_days": raw.get(spec.label_column),
                        "no_deal_reason_code": raw.get("no_deal_reason_code"),
                        "deal_terms": raw.get("deal_terms", {}),
                        "source_authority": raw.get("source_authority", ""),
                    }
                )
            except (TypeError, ValueError) as exc:
                raise ModelReadyDataError(
                    f"{spec.key}: row is not backed by a canonical avm.deal_outcomes record"
                ) from exc
            # The label and event columns are consistency projections of the
            # canonical outcome, not an independent source of truth.
            if deal_outcome.duration_days != label or (
                spec.event_column
                and deal_outcome.sold != bool(raw[spec.event_column])
            ):
                raise ModelReadyDataError(
                    f"{spec.key}: liquidity labels do not match canonical deal outcome"
                )
        feature_values = {name: _feature_value(raw.get(name)) for name in spec.feature_columns}
        if any(value is None for value in feature_values.values()):
            continue
        segment_value = str(raw.get(spec.segment_column) or "").strip()
        if not segment_value:
            continue
        feature_snapshot_time = _timestamp(raw["feature_snapshot_time"])
        prediction_origin_time = _timestamp(raw["prediction_origin_time"])
        snapshot_maturity_time = (
            _timestamp(raw[spec.label_maturity_column])
            if spec.label_maturity_column
            else _label_maturity_time(temporal_value)
        )
        effective_maturity_time = (
            _survival_label_maturity_time(
                base_maturity_time=snapshot_maturity_time,
                temporal_value=temporal_value,
                deal_outcome=deal_outcome,
            )
            if deal_outcome is not None
            else snapshot_maturity_time
        )
        if feature_snapshot_time >= prediction_origin_time:
            raise ModelReadyDataError(
                f"{spec.key}: feature_snapshot_time must precede prediction_origin_time"
            )
        if (
            feature_snapshot_time > loaded.as_of_time
            or prediction_origin_time > loaded.as_of_time
        ):
            raise ModelReadyDataError(
                f"{spec.key}: feature_snapshot_time and prediction_origin_time "
                "must not exceed training as_of_time"
            )
        if effective_maturity_time > loaded.as_of_time:
            raise ModelReadyDataError(f"{spec.key}: label is not mature at training as_of_time")
        labels: dict[str, Any] = {
            spec.label_name: deal_outcome.duration_days if deal_outcome else label
        }
        if spec.event_column:
            if spec.event_column not in raw or raw[spec.event_column] is None:
                continue
            labels["event_observed"] = deal_outcome.sold if deal_outcome else bool(raw[spec.event_column])
        source_entity = str(raw.get("entity_id") or "")
        entity_id = f"{source_entity}:{temporal_value.isoformat()}"
        raw_source_ids = raw.get("source_snapshot_ids") or ()
        if isinstance(raw_source_ids, str):
            raw_source_ids = (raw_source_ids,)
        source_snapshot_ids = tuple(
            sorted(
                {
                    lineage_id,
                    *(
                        str(source_id).strip()
                        for source_id in raw_source_ids
                        if str(source_id).strip()
                    ),
                }
            )
        )
        if len(source_snapshot_ids) == 1:
            raise ModelReadyDataError(f"{spec.key}: canonical source snapshot lineage is required")
        mapping = {
            "view_name": str(raw["view_name"]),
            "view_version": str(raw["view_version"]),
            "entity_id": entity_id,
            "feature_snapshot_time": feature_snapshot_time,
            "prediction_origin_time": prediction_origin_time,
            "source_snapshot_ids": list(source_snapshot_ids),
            "data_quality_score": _optional_quality_score(
                raw.get("data_quality_score"),
                field_name="data_quality_score",
                model_key=spec.key,
            ),
            "confidence": _optional_quality_score(
                raw.get("confidence"),
                field_name="confidence",
                model_key=spec.key,
            ),
            "is_training_eligible": True,
            "is_scoring_eligible": bool(raw.get("is_scoring_eligible", True)),
            "exclusion_reason": "",
            "features": feature_values,
            "labels": labels,
            # DatasetSnapshot PIT gate only allows post-snapshot maturity for horizon_weeks views;
            # keep the view-declared maturity in mapping and enforce settlement maturity via PreparedRow.
            "label_maturity_time": snapshot_maturity_time,
            "training_as_of_time": loaded.as_of_time,
        }
        prepared.append(
            PreparedRow(
                mapping=mapping,
                temporal_value=temporal_value,
                segment_value=segment_value,
                deal_outcome=deal_outcome,
                label_maturity_time=effective_maturity_time,
            )
        )
    if not prepared:
        raise ModelReadyDataError(f"{spec.key}: no complete rows remain after validation")
    return tuple(sorted(prepared, key=lambda row: (row.temporal_value, row.mapping["entity_id"])))


def _validate_regression_temporally(
    spec: ModelSpec,
    training_rows: Sequence[PreparedRow],
    holdout_rows: Sequence[PreparedRow],
    *,
    trainer: RegressionTrainer = train_oss_estimator,
) -> TemporalValidationReport:
    cutoff, maturity_cutoff, max_training_maturity = _validate_temporal_partition(
        training_rows, holdout_rows
    )
    feature_rows = [row.mapping["features"] for row in training_rows]
    labels = [float(row.mapping["labels"][spec.label_name]) for row in training_rows]
    training_labels = np.asarray(labels, dtype=float)
    if not np.all(np.isfinite(training_labels)):
        raise ModelReadyDataError("validation arrays must contain finite values")
    trained = trainer(
        algorithm=spec.algorithm,
        feature_rows=feature_rows,
        labels=labels,
        feature_names=spec.feature_columns,
        backtest_groups=_backtest_groups(spec, training_rows),
    )
    holdout_features = [row.mapping["features"] for row in holdout_rows]
    holdout_labels = np.asarray(
        [float(row.mapping["labels"][spec.label_name]) for row in holdout_rows],
        dtype=float,
    )
    predictions = np.asarray(trained.estimator.predict(holdout_features), dtype=float)
    lower, upper, candidate_interval_reason = _extract_prediction_interval(
        trained.estimator,
        holdout_features,
        expected_shape=holdout_labels.shape,
    )
    baseline = np.full_like(holdout_labels, float(np.mean(training_labels)))
    baseline_lower, baseline_upper = _baseline_interval(trained, baseline)
    metrics, candidate_evidence = _regression_metrics(
        holdout_labels,
        predictions,
        lower,
        upper,
        interval_unavailable_reason=candidate_interval_reason,
    )
    baseline_metrics, baseline_evidence = _regression_metrics(
        holdout_labels,
        baseline,
        baseline_lower,
        baseline_upper,
        interval_unavailable_reason="baseline_prediction_interval_unavailable",
    )
    evaluation_evidence = _pair_evaluation_evidence(
        labels=holdout_labels,
        candidate_evidence=candidate_evidence,
        baseline_evidence=baseline_evidence,
        maturity_evidence={
            "training_label_maturity_cutoff": maturity_cutoff.isoformat(),
            "max_training_label_maturity_time": max_training_maturity.isoformat(),
            "training_labels_mature_at_cutoff": True,
        },
    )
    comparison = _compare_metric_evidence(
        candidate_metrics=metrics,
        baseline_metrics=baseline_metrics,
        candidate_evidence=candidate_evidence,
        baseline_evidence=baseline_evidence,
    )
    segments, excluded_segments, segment_failures = _segment_validation(
        spec,
        holdout_rows,
        holdout_labels,
        predictions,
        baseline,
        lower,
        upper,
        baseline_lower=baseline_lower,
        baseline_upper=baseline_upper,
        candidate_interval_unavailable_reason=candidate_interval_reason,
        baseline_interval_unavailable_reason="baseline_prediction_interval_unavailable",
    )
    horizons = _horizon_evidence(
        spec,
        training_rows,
        holdout_rows,
        holdout_labels,
        predictions,
        baseline,
        lower,
        upper,
        baseline_lower=baseline_lower,
        baseline_upper=baseline_upper,
        candidate_interval_unavailable_reason=candidate_interval_reason,
        baseline_interval_unavailable_reason="baseline_prediction_interval_unavailable",
    )
    failures: list[str] = []
    normalized_mae = metrics["normalized_mae"]
    if normalized_mae is None:
        failures.append("temporal normalized_mae is unavailable due to zero actual denominator")
    elif normalized_mae > spec.max_normalized_mae:
        failures.append(
            f"temporal normalized_mae {normalized_mae:.6f} exceeds {spec.max_normalized_mae:.6f}"
        )
    p80_coverage = metrics["p80_coverage"]
    if p80_coverage is None:
        failures.append(
            f"temporal p80_coverage is unavailable ({candidate_evidence['interval_unavailable_reason']}); "
            f"minimum required is {spec.min_p80_coverage:.6f}"
        )
    elif p80_coverage < spec.min_p80_coverage:
        failures.append(
            f"temporal p80_coverage {p80_coverage:.6f} is below {spec.min_p80_coverage:.6f}"
        )
    failures.extend(segment_failures)
    return TemporalValidationReport(
        passed=not failures,
        model_name=spec.model_name,
        algorithm=trained.resolved_algorithm,
        training_rows=len(training_rows),
        holdout_rows=len(holdout_rows),
        cutoff=cutoff.isoformat(),
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        segments=segments,
        failed_rules=tuple(failures),
        baseline_name="temporal_training_mean",
        evaluation_evidence=evaluation_evidence,
        comparison=comparison,
        excluded_segments=excluded_segments,
        horizons=horizons,
    )


def _validate_survival_temporally(
    spec: ModelSpec,
    training_rows: Sequence[PreparedRow],
    holdout_rows: Sequence[PreparedRow],
) -> TemporalValidationReport:
    cutoff, maturity_cutoff, max_training_maturity = _validate_temporal_partition(
        training_rows, holdout_rows
    )
    records = [
        _liquidity_training_record(row, spec)
        for row in training_rows
    ]
    training_durations = np.asarray([record.duration_days for record in records], dtype=float)
    if not np.all(np.isfinite(training_durations)):
        raise ModelReadyDataError("validation arrays must contain finite values")
    adapter = LifelinesLiquiditySurvivalAdapter().fit(records)
    labels = np.asarray(
        [float(row.mapping["labels"][spec.label_name]) for row in holdout_rows],
        dtype=float,
    )
    predictions = np.asarray(
        [
            adapter.predict(
                {name: float(row.mapping["features"][name]) for name in spec.feature_columns}
            ).expected_days
            for row in holdout_rows
        ],
        dtype=float,
    )
    baseline = np.full_like(
        labels,
        float(np.mean(training_durations)),
    )
    metrics, candidate_evidence = _regression_metrics(
        labels,
        predictions,
        None,
        None,
        interval_unavailable_reason="survival_prediction_interval_unavailable",
    )
    event_evidence = _survival_event_evidence(holdout_rows)
    metrics["observed_event_rate"] = event_evidence["observed_event_rate"]
    baseline_metrics, baseline_evidence = _regression_metrics(
        labels,
        baseline,
        None,
        None,
        interval_unavailable_reason="baseline_prediction_interval_unavailable",
    )
    evaluation_evidence = _pair_evaluation_evidence(
        labels=labels,
        candidate_evidence=candidate_evidence,
        baseline_evidence=baseline_evidence,
        event_evidence=event_evidence,
        maturity_evidence={
            "training_label_maturity_cutoff": maturity_cutoff.isoformat(),
            "max_training_label_maturity_time": max_training_maturity.isoformat(),
            "training_labels_mature_at_cutoff": True,
        },
    )
    comparison = _compare_metric_evidence(
        candidate_metrics=metrics,
        baseline_metrics=baseline_metrics,
        candidate_evidence=candidate_evidence,
        baseline_evidence=baseline_evidence,
        event_evidence=event_evidence,
    )
    segments, excluded_segments, segment_failures = _segment_validation(
        spec,
        holdout_rows,
        labels,
        predictions,
        baseline,
        None,
        None,
        candidate_interval_unavailable_reason="survival_prediction_interval_unavailable",
        baseline_interval_unavailable_reason="baseline_prediction_interval_unavailable",
    )
    failures: list[str] = []
    normalized_mae = metrics["normalized_mae"]
    if normalized_mae is None:
        failures.append("temporal normalized_mae is unavailable due to zero actual denominator")
    elif normalized_mae > spec.max_normalized_mae:
        failures.append(
            f"temporal normalized_mae {normalized_mae:.6f} exceeds {spec.max_normalized_mae:.6f}"
        )
    if metrics["observed_event_rate"] <= 0.0:
        failures.append("temporal holdout has no observed survival events")
    failures.extend(segment_failures)
    return TemporalValidationReport(
        passed=not failures,
        model_name=spec.model_name,
        algorithm="lifelines_coxph",
        training_rows=len(training_rows),
        holdout_rows=len(holdout_rows),
        cutoff=cutoff.isoformat(),
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        segments=segments,
        failed_rules=tuple(failures),
        baseline_name="temporal_training_mean",
        evaluation_evidence=evaluation_evidence,
        comparison=comparison,
        excluded_segments=excluded_segments,
    )


def _liquidity_training_record(row: PreparedRow, spec: ModelSpec):
    """Project a survival training record from the canonical deal outcome."""
    if spec.kind is not ModelKind.SURVIVAL or row.deal_outcome is None:
        raise ModelReadyDataError(
            f"{spec.key}: liquidity training requires a canonical deal outcome"
        )
    return row.deal_outcome.to_liquidity_training_record(
        {
            name: float(row.mapping["features"][name])
            for name in spec.feature_columns
        }
    )


def _backtest_groups(
    spec: ModelSpec,
    rows: Sequence[PreparedRow],
) -> list[str] | None:
    if not spec.backtest_group_columns:
        return None
    return [
        "|".join(str(row.mapping["features"].get(name, "")) for name in spec.backtest_group_columns)
        for row in rows
    ]


def _row_prediction_origin_time(row: PreparedRow) -> datetime:
    value = row.mapping.get("prediction_origin_time")
    return _timestamp(value) if value is not None else row.temporal_value


def _parse_survival_settlement(value: Any) -> tuple[datetime, datetime]:
    """Parse canonical settlement_date into (earliest_known_time, maturity_time) UTC."""
    try:
        if isinstance(value, datetime):
            parsed = _timestamp(value)
            return parsed, parsed
        if isinstance(value, date):
            parsed = _timestamp(value)
            return parsed, _label_maturity_time(parsed)
        raw_text = str(value).strip()
        parsed = _timestamp(raw_text)
        is_date_only = (
            "T" not in raw_text and " " not in raw_text and parsed.time() == time.min
        )
        return parsed, (_label_maturity_time(parsed) if is_date_only else parsed)
    except (TypeError, ValueError) as exc:
        raise ModelReadyDataError("survival row has invalid canonical settlement_date") from exc


def _survival_label_maturity_time(
    *,
    base_maturity_time: datetime,
    temporal_value: datetime,
    deal_outcome: DealOutcome,
) -> datetime:
    """Return the earliest UTC timestamp when a canonical survival outcome is mature."""
    if deal_outcome.sold and deal_outcome.settlement_date is None:
        raise ModelReadyDataError(
            "survival sold outcome requires canonical settlement_date for maturity validation"
        )
    candidates = [base_maturity_time]
    duration_end = temporal_value + timedelta(days=float(deal_outcome.duration_days))
    if temporal_value.time() == time.min and duration_end.time() == time.min:
        candidates.append(_label_maturity_time(duration_end))
    else:
        candidates.append(duration_end)
    if deal_outcome.settlement_date is not None:
        settlement_known, settlement_maturity = _parse_survival_settlement(
            deal_outcome.settlement_date
        )
        precedes_observation = (
            settlement_maturity <= temporal_value
            if settlement_maturity > settlement_known
            else settlement_known < temporal_value
        )
        if precedes_observation:
            raise ModelReadyDataError(
                "survival canonical settlement_date cannot precede observation_date"
            )
        candidates.append(settlement_maturity)
    return max(candidates)


def _row_label_maturity_time(row: PreparedRow) -> datetime:
    if row.label_maturity_time is not None:
        maturity_time = _timestamp(row.label_maturity_time)
    else:
        value = row.mapping.get("label_maturity_time")
        maturity_time = (
            _timestamp(value) if value is not None else _label_maturity_time(row.temporal_value)
        )
    if row.deal_outcome is not None:
        maturity_time = _survival_label_maturity_time(
            base_maturity_time=maturity_time,
            temporal_value=row.temporal_value,
            deal_outcome=row.deal_outcome,
        )
    return maturity_time


def _row_training_availability_time(row: PreparedRow) -> datetime:
    """A mature label alone does not make a delayed feature row available."""
    return max(
        _row_label_maturity_time(row),
        _timestamp(row.mapping["feature_snapshot_time"]),
        _row_prediction_origin_time(row),
    )


def _survival_outcome_known_time(row: PreparedRow) -> datetime:
    """Return the earliest UTC timestamp when a survival row's outcome is already known."""
    maturity_time = _row_label_maturity_time(row)
    deal_outcome = row.deal_outcome
    if deal_outcome is None:
        return maturity_time
    candidates = [
        maturity_time,
        row.temporal_value + timedelta(days=float(deal_outcome.duration_days)),
    ]
    if deal_outcome.settlement_date is not None:
        settlement_known, _ = _parse_survival_settlement(deal_outcome.settlement_date)
        candidates.append(settlement_known)
    return min(candidates)


def _validate_row_causal_bounds(rows: Sequence[PreparedRow]) -> None:
    """Ensure every row respects feature<prediction order and training as_of_time bounds."""
    for row in rows:
        feature_snapshot_time = _timestamp(row.mapping["feature_snapshot_time"])
        prediction_origin_time = _row_prediction_origin_time(row)
        if feature_snapshot_time >= prediction_origin_time:
            raise ModelReadyDataError(
                "temporal validation rejected row: "
                "feature_snapshot_time must precede prediction_origin_time"
            )
        raw_as_of = row.mapping.get("training_as_of_time")
        if raw_as_of is not None:
            as_of_time = _timestamp(raw_as_of)
            if feature_snapshot_time > as_of_time or prediction_origin_time > as_of_time:
                raise ModelReadyDataError(
                    "temporal validation rejected row: feature_snapshot_time and "
                    "prediction_origin_time must not exceed training as_of_time "
                    f"{as_of_time.isoformat()}"
                )
            if _row_label_maturity_time(row) > as_of_time:
                raise ModelReadyDataError(
                    "temporal validation rejected row: label is not mature at "
                    f"training as_of_time {as_of_time.isoformat()}"
                )


def _validate_holdout_rows(holdout_rows: Sequence[PreparedRow]) -> None:
    """Reject holdout rows whose outcome is already known at snapshot or prediction time."""
    invalid_survival = 0
    invalid_horizon = 0
    for row in holdout_rows:
        feature_snapshot_time = _timestamp(row.mapping["feature_snapshot_time"])
        prediction_origin_time = _row_prediction_origin_time(row)
        if row.deal_outcome is not None:
            outcome_known_time = _survival_outcome_known_time(row)
            if (
                feature_snapshot_time >= outcome_known_time
                or prediction_origin_time >= outcome_known_time
            ):
                invalid_survival += 1
        elif (
            isinstance(row.mapping.get("features"), Mapping)
            and row.mapping["features"].get("horizon_weeks") is not None
        ):
            maturity_time = _row_label_maturity_time(row)
            if (
                feature_snapshot_time >= maturity_time
                or prediction_origin_time >= maturity_time
            ):
                invalid_horizon += 1
    if invalid_survival > 0:
        raise ModelReadyDataError(
            f"temporal validation rejected {invalid_survival} holdout survival row(s): "
            "survival outcome is already known at feature_snapshot_time or prediction_origin_time"
        )
    if invalid_horizon > 0:
        raise ModelReadyDataError(
            f"temporal validation rejected {invalid_horizon} holdout forecast row(s): "
            "horizon label is already mature at feature_snapshot_time or prediction_origin_time"
        )


def _holdout_maturity_cutoff(holdout_rows: Sequence[PreparedRow]) -> datetime:
    min_holdout_time = min(row.temporal_value for row in holdout_rows)
    first_holdout_prediction_time = min(_row_prediction_origin_time(row) for row in holdout_rows)
    return min(min_holdout_time, first_holdout_prediction_time)


def _temporal_split(
    rows: Sequence[PreparedRow],
    *,
    holdout_fraction: float,
) -> tuple[tuple[PreparedRow, ...], tuple[PreparedRow, ...]]:
    _validate_row_causal_bounds(rows)
    unique_times = sorted({row.temporal_value for row in rows})
    if len(unique_times) < 2:
        raise ModelReadyDataError(
            "temporal validation requires at least two distinct observation times"
        )
    split_index = max(
        1, min(len(unique_times) - 1, int(len(unique_times) * (1 - holdout_fraction)))
    )
    cutoff = unique_times[split_index]
    holdout = tuple(row for row in rows if row.temporal_value >= cutoff)
    if len(holdout) < 1:
        raise ModelReadyDataError("temporal split produced an empty or undersized partition")
    _validate_holdout_rows(holdout)
    maturity_cutoff = _holdout_maturity_cutoff(holdout)
    pre_cutoff = tuple(row for row in rows if row.temporal_value < cutoff)
    training = tuple(
        row for row in pre_cutoff if _row_training_availability_time(row) <= maturity_cutoff
    )
    if len(training) < 2:
        if len(training) < len(pre_cutoff):
            raise ModelReadyDataError(
                "temporal split produced an undersized available training partition "
                f"({len(training)} available row(s), {len(pre_cutoff) - len(training)} "
                "immature row(s) or unavailable features/predictions excluded at "
                f"holdout cutoff {maturity_cutoff.isoformat()})"
            )
        raise ModelReadyDataError("temporal split produced an empty or undersized partition")
    return training, holdout


def _validate_temporal_partition(
    training_rows: Sequence[PreparedRow],
    holdout_rows: Sequence[PreparedRow],
) -> tuple[datetime, datetime, datetime]:
    """Verify observation order and the split's full row-availability boundary."""
    if len(training_rows) < 2 or not holdout_rows:
        raise ModelReadyDataError(
            "temporal validation requires non-empty training (>=2) and holdout partitions"
        )
    _validate_row_causal_bounds(training_rows)
    _validate_row_causal_bounds(holdout_rows)
    max_training_time = max(row.temporal_value for row in training_rows)
    min_holdout_time = min(row.temporal_value for row in holdout_rows)
    if max_training_time >= min_holdout_time:
        raise ModelReadyDataError(
            "temporal validation requires all training rows to precede holdout cutoff"
        )
    _validate_holdout_rows(holdout_rows)
    maturity_cutoff = _holdout_maturity_cutoff(holdout_rows)
    unavailable_count = sum(
        _row_training_availability_time(row) > maturity_cutoff for row in training_rows
    )
    if unavailable_count > 0:
        raise ModelReadyDataError(
            f"temporal validation rejected {unavailable_count} training row(s): "
            "labels are not mature by holdout cutoff or features/predictions "
            f"are not available by holdout cutoff {maturity_cutoff.isoformat()}"
        )
    return (
        min_holdout_time,
        maturity_cutoff,
        max(_row_label_maturity_time(row) for row in training_rows),
    )


def _extract_prediction_interval(
    estimator: Any,
    holdout_features: Sequence[Mapping[str, Any]],
    *,
    expected_shape: tuple[int, ...],
) -> tuple[np.ndarray | None, np.ndarray | None, str]:
    """Extract optional prediction interval arrays without inventing intervals."""
    predict_interval = getattr(estimator, "predict_interval", None)
    if not callable(predict_interval):
        return None, None, "prediction_interval_unavailable"
    raw_interval = predict_interval(holdout_features)
    if raw_interval is None:
        return None, None, "prediction_interval_unavailable"
    if (
        not isinstance(raw_interval, Sequence)
        or isinstance(raw_interval, (str, bytes, bytearray))
        or len(raw_interval) != 2
    ):
        raise ModelReadyDataError("prediction interval must return a (lower, upper) pair")
    lower_raw, upper_raw = raw_interval
    if lower_raw is None or upper_raw is None:
        return None, None, "prediction_interval_unavailable"
    try:
        lower = np.asarray(lower_raw, dtype=float)
        upper = np.asarray(upper_raw, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ModelReadyDataError("prediction interval bounds must be numeric") from exc
    if lower.shape != expected_shape or upper.shape != expected_shape:
        raise ModelReadyDataError("validation arrays have inconsistent shapes")
    return lower, upper, "prediction_interval_unavailable"


def _baseline_interval(
    trained: EstimatorTrainingResult,
    baseline: np.ndarray,
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Give the mean baseline the same out-of-fold calibration as the candidate.

    The radius comes from the trainer's pre-cutoff backtest, so no holdout label
    reaches it. A trainer that reports no backtest leaves the interval missing.
    """
    backtest = getattr(trained, "backtest", None)
    if backtest is None:
        return None, None
    residuals = np.abs(
        np.asarray(backtest.labels, dtype=float)
        - np.asarray(backtest.baseline_predictions, dtype=float)
    )
    radius = _finite_sample_quantile(residuals, coverage=0.8)
    return baseline - radius, baseline + radius


def _survival_event_evidence(rows: Sequence[PreparedRow]) -> dict[str, Any]:
    """Summarize observed survival events and comparability for a holdout slice."""
    event_count = sum(
        1 for row in rows if bool(row.mapping["labels"]["event_observed"])
    )
    event_rate = float(event_count / len(rows)) if rows else 0.0
    events_available = event_count > 0
    return {
        "observed_event_count": event_count,
        "observed_event_rate": event_rate,
        "observed_events_available": events_available,
        "observed_events_unavailable_reason": (
            None if events_available else "no_observed_events"
        ),
    }


def _pair_evaluation_evidence(
    *,
    labels: np.ndarray,
    candidate_evidence: Mapping[str, Any],
    baseline_evidence: Mapping[str, Any],
    event_evidence: Mapping[str, Any] | None = None,
    maturity_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bundle same-index candidate and baseline error evidence."""
    payload: dict[str, Any] = {
        "record_count": int(labels.size),
        "actual_sum": float(np.sum(labels)),
        "abs_actual_sum": float(np.sum(np.abs(labels))),
        "same_holdout_index": True,
        "candidate": dict(candidate_evidence),
        "baseline": dict(baseline_evidence),
    }
    if event_evidence is not None:
        payload.update(dict(event_evidence))
    if maturity_evidence is not None:
        payload.update(dict(maturity_evidence))
    return payload


def _compare_metric_evidence(
    *,
    candidate_metrics: Mapping[str, float | None],
    baseline_metrics: Mapping[str, float | None],
    candidate_evidence: Mapping[str, Any],
    baseline_evidence: Mapping[str, Any],
    event_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare candidate and baseline metrics with explicit comparability guards."""
    events_available = (
        True
        if event_evidence is None
        else bool(event_evidence.get("observed_events_available"))
    )
    events_unavailable_reason = (
        None
        if events_available
        else str(
            event_evidence.get("observed_events_unavailable_reason")
            or "no_observed_events"
        )
    )
    wape_inputs_available = (
        bool(candidate_evidence.get("wape_available"))
        and bool(baseline_evidence.get("wape_available"))
        and candidate_metrics.get("wape") is not None
        and baseline_metrics.get("wape") is not None
    )
    wape_input_reason: str | None = None
    if not wape_inputs_available:
        wape_input_reason = str(
            candidate_evidence.get("wape_unavailable_reason")
            or baseline_evidence.get("wape_unavailable_reason")
            or "wape_unavailable"
        )
    non_comparable_reasons = [
        reason
        for reason in (wape_input_reason, events_unavailable_reason)
        if reason
    ]
    wape_comparable = wape_inputs_available and events_available
    point_metrics_comparable = wape_comparable
    wape_non_comparable_reason = (
        None
        if wape_comparable
        else ";".join(dict.fromkeys(non_comparable_reasons))
    )
    cand_cov_avail = (
        bool(candidate_evidence.get("interval_available"))
        and candidate_metrics.get("p80_coverage") is not None
    )
    base_cov_avail = (
        bool(baseline_evidence.get("interval_available"))
        and baseline_metrics.get("p80_coverage") is not None
    )
    interval_coverage_comparable = cand_cov_avail and base_cov_avail and events_available
    interval_reasons: list[str] = []
    if not cand_cov_avail:
        interval_reasons.append(
            str(
                candidate_evidence.get("interval_unavailable_reason")
                or "prediction_interval_unavailable"
            )
        )
    if not base_cov_avail:
        interval_reasons.append(
            str(
                baseline_evidence.get("interval_unavailable_reason")
                or "baseline_prediction_interval_unavailable"
            )
        )
    if not events_available and events_unavailable_reason is not None:
        interval_reasons.append(events_unavailable_reason)
    return {
        "point_metrics_comparable": point_metrics_comparable,
        "point_metrics_non_comparable_reason": wape_non_comparable_reason,
        "wape_comparable": wape_comparable,
        "wape_non_comparable_reason": wape_non_comparable_reason,
        "mae_delta": (
            float(candidate_metrics["mae"]) - float(baseline_metrics["mae"])
            if point_metrics_comparable
            else None
        ),
        "wape_delta": (
            float(candidate_metrics["wape"]) - float(baseline_metrics["wape"])
            if wape_comparable
            else None
        ),
        "bias_delta": (
            float(candidate_metrics["bias"]) - float(baseline_metrics["bias"])
            if point_metrics_comparable
            else None
        ),
        "interval_coverage_comparable": interval_coverage_comparable,
        "interval_coverage_non_comparable_reason": (
            None
            if interval_coverage_comparable
            else ";".join(dict.fromkeys(interval_reasons))
        ),
        "p80_coverage_delta": (
            float(candidate_metrics["p80_coverage"]) - float(baseline_metrics["p80_coverage"])
            if interval_coverage_comparable
            else None
        ),
    }


def _numeric_metrics(values: Mapping[str, Any]) -> dict[str, float]:
    """Return only finite numeric metric entries for float-strict registry consumers."""
    return {
        str(name): float(value)
        for name, value in values.items()
        if not isinstance(value, bool)
        and isinstance(value, (int, float, np.integer, np.floating))
        and math.isfinite(float(value))
    }


def _json_safe_copy(value: Any) -> Any:
    """Recursively convert mappings/sequences/numpy scalars into JSON-safe types."""
    if isinstance(value, Mapping):
        return {str(key): _json_safe_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_copy(item) for item in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        numeric = float(value)
        return numeric if math.isfinite(numeric) else None
    return value


def _segment_identity(spec: ModelSpec, row: PreparedRow) -> tuple[tuple[str, str], ...]:
    """Identify the cohort of a row the way the spec groups its backtest folds.

    Forecast folds are keyed by (tenant_id, store_id): a store_id is unique only
    inside its tenant, so equal store ids of two tenants are separate cohorts.
    """
    scope = (
        spec.backtest_group_columns
        if spec.segment_column in spec.backtest_group_columns
        else ()
    )
    return (
        *(
            (name, str(row.mapping["features"].get(name, "")))
            for name in scope
            if name != spec.segment_column
        ),
        (spec.segment_column, row.segment_value),
    )


def _segment_fields(identity: tuple[tuple[str, str], ...]) -> dict[str, str]:
    *scope, (segment_name, segment_value) = identity
    return {**dict(scope), "segment_name": segment_name, "segment_value": segment_value}


def _evaluate_holdout_slice(
    spec: ModelSpec,
    rows: Sequence[PreparedRow],
    indexes: Sequence[int],
    labels: np.ndarray,
    predictions: np.ndarray,
    baseline_predictions: np.ndarray,
    lower: np.ndarray | None,
    upper: np.ndarray | None,
    *,
    baseline_lower: np.ndarray | None = None,
    baseline_upper: np.ndarray | None = None,
    candidate_interval_unavailable_reason: str,
    baseline_interval_unavailable_reason: str,
) -> dict[str, Any]:
    """Score candidate and baseline on the same holdout rows of one cohort."""
    selected = np.asarray(indexes, dtype=int)
    slice_labels = labels[selected]
    candidate_metrics, candidate_evidence = _regression_metrics(
        slice_labels,
        predictions[selected],
        lower[selected] if lower is not None else None,
        upper[selected] if upper is not None else None,
        interval_unavailable_reason=candidate_interval_unavailable_reason,
    )
    baseline_metrics, baseline_evidence = _regression_metrics(
        slice_labels,
        baseline_predictions[selected],
        baseline_lower[selected] if baseline_lower is not None else None,
        baseline_upper[selected] if baseline_upper is not None else None,
        interval_unavailable_reason=baseline_interval_unavailable_reason,
    )
    event_evidence: dict[str, Any] | None = None
    if spec.kind is ModelKind.SURVIVAL:
        event_evidence = _survival_event_evidence([rows[index] for index in indexes])
        candidate_metrics["observed_event_rate"] = event_evidence["observed_event_rate"]
    return {
        "record_count": len(indexes),
        "metrics": candidate_metrics,
        "baseline_metrics": baseline_metrics,
        "evidence": _pair_evaluation_evidence(
            labels=slice_labels,
            candidate_evidence=candidate_evidence,
            baseline_evidence=baseline_evidence,
            event_evidence=event_evidence,
        ),
        "comparison": _compare_metric_evidence(
            candidate_metrics=candidate_metrics,
            baseline_metrics=baseline_metrics,
            candidate_evidence=candidate_evidence,
            baseline_evidence=baseline_evidence,
            event_evidence=event_evidence,
        ),
    }


def _horizon_evidence(
    spec: ModelSpec,
    training_rows: Sequence[PreparedRow],
    holdout_rows: Sequence[PreparedRow],
    labels: np.ndarray,
    predictions: np.ndarray,
    baseline_predictions: np.ndarray,
    lower: np.ndarray | None,
    upper: np.ndarray | None,
    *,
    baseline_lower: np.ndarray | None = None,
    baseline_upper: np.ndarray | None = None,
    candidate_interval_unavailable_reason: str,
    baseline_interval_unavailable_reason: str,
) -> tuple[Mapping[str, Any], ...]:
    """Report every contract horizon and its cohorts over the rolling origins.

    Horizons and cohorts are disclosure only: no approved per-horizon threshold
    exists, so a horizon without comparable evidence is named with its reason
    instead of disappearing behind the pooled holdout metrics.
    """
    if "horizon_weeks" not in spec.feature_columns:
        return ()

    def entry(indexes: Sequence[int], training_count: int) -> dict[str, Any]:
        origins = sorted({_row_prediction_origin_time(holdout_rows[index]) for index in indexes})
        coverage: dict[str, Any] = {
            "record_count": len(indexes),
            "training_record_count": training_count,
            "minimum_rows": spec.minimum_segment_rows,
            "rolling_origin_count": len(origins),
            "first_rolling_origin": origins[0].isoformat() if origins else None,
            "last_rolling_origin": origins[-1].isoformat() if origins else None,
        }
        if not indexes:
            return {**coverage, "comparable": False, "reason": "no_holdout_observations"}
        if len(indexes) < spec.minimum_segment_rows:
            return {**coverage, "comparable": False, "reason": "insufficient_holdout_rows"}
        evaluation = _evaluate_holdout_slice(
            spec,
            holdout_rows,
            indexes,
            labels,
            predictions,
            baseline_predictions,
            lower,
            upper,
            baseline_lower=baseline_lower,
            baseline_upper=baseline_upper,
            candidate_interval_unavailable_reason=candidate_interval_unavailable_reason,
            baseline_interval_unavailable_reason=baseline_interval_unavailable_reason,
        )
        comparison = evaluation["comparison"]
        return {
            **coverage,
            "comparable": comparison["point_metrics_comparable"],
            "reason": comparison["point_metrics_non_comparable_reason"],
            **evaluation,
        }

    def horizon_of(row: PreparedRow) -> int:
        return int(row.mapping["features"]["horizon_weeks"])

    cohorts = sorted({_segment_identity(spec, row) for row in (*training_rows, *holdout_rows)})
    horizons: list[Mapping[str, Any]] = []
    for horizon_weeks in FORECASTOPS_HORIZON_WEEKS:
        horizon_training = [row for row in training_rows if horizon_of(row) == horizon_weeks]
        indexes = [
            index for index, row in enumerate(holdout_rows) if horizon_of(row) == horizon_weeks
        ]
        horizons.append(
            {
                "horizon_weeks": horizon_weeks,
                "release_gating": False,
                **entry(indexes, len(horizon_training)),
                "cohorts": [
                    {
                        **_segment_fields(cohort),
                        **entry(
                            [
                                index
                                for index in indexes
                                if _segment_identity(spec, holdout_rows[index]) == cohort
                            ],
                            sum(
                                _segment_identity(spec, row) == cohort for row in horizon_training
                            ),
                        ),
                    }
                    for cohort in cohorts
                ],
            }
        )
    return tuple(horizons)


def _performance_thresholds(spec: ModelSpec) -> tuple[MetricThreshold, ...]:
    """Return the model spec's approved absolute gates."""
    return (
        MetricThreshold("normalized_mae", max_value=spec.max_normalized_mae),
        (
            MetricThreshold("observed_event_rate", min_value=0.02)
            if spec.kind is ModelKind.SURVIVAL
            else MetricThreshold("p80_coverage", min_value=spec.min_p80_coverage)
        ),
    )


def _apply_performance_policy(
    spec: ModelSpec,
    temporal: TemporalValidationReport,
    decision_policy: DecisionPolicy,
    *,
    version: str,
    snapshot_id: str,
    code_version: str,
) -> TemporalValidationReport:
    """Hold the temporal holdout to the approved policy with the release gate's rules.

    ``evaluate_backtest_run`` also decides the receipt the release gate reads, so
    a metric whose policy bounds degradation fails here too when its baseline is
    missing. Metrics the temporal report already rejected are not named twice.
    """
    gate = evaluate_backtest_run(
        model_name=spec.model_name,
        model_version=version,
        dataset_snapshot_id=snapshot_id,
        code_version=code_version,
        metrics=temporal.metrics,
        baseline_metrics=temporal.baseline_metrics,
        thresholds=_performance_thresholds(spec),
        decision_policy=decision_policy,
    )
    failures = tuple(
        f"temporal holdout vs {temporal.baseline_name}: {failure.message}"
        for failure in gate.failed_rules
        if not any(
            rule.startswith(f"temporal {failure.rule_name.removeprefix('backtest:')} ")
            for rule in temporal.failed_rules
        )
    )
    if not failures:
        return temporal
    return replace(
        temporal,
        passed=False,
        failed_rules=(*temporal.failed_rules, *failures),
    )


def _optional_quality_score(
    value: Any,
    *,
    field_name: str,
    model_key: str,
) -> float | None:
    """Return a finite measured quality score, keeping missing/blank unknown."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ModelReadyDataError(
            f"{model_key}: {field_name} must be a finite numeric score"
        )
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ModelReadyDataError(
            f"{model_key}: {field_name} must be a finite numeric score"
        ) from exc
    if not math.isfinite(parsed):
        raise ModelReadyDataError(
            f"{model_key}: {field_name} must be a finite numeric score"
        )
    return parsed


def _measured_scores(rows: Sequence[Mapping[str, Any]], field_name: str) -> list[float]:
    scores: list[float] = []
    for row in rows:
        value = row.get(field_name)
        if value in (None, "") or isinstance(value, bool):
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed):
            scores.append(parsed)
    return scores


def _unavailable_reason(
    rows: Sequence[Mapping[str, Any]],
    field_name: str,
    measured_count: int,
) -> str | None:
    if measured_count == len(rows):
        return None
    if any(field_name in row for row in rows):
        return f"{field_name}_missing_on_some_rows"
    return f"{field_name}_not_selected_by_model_ready_source"


def _sample_quality_evidence(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize the sample quality the loader delivered, never a model score.

    ``ModelSpec.required_columns`` selects ``data_quality_score`` and
    ``confidence`` from the model-ready source. Unmeasured rows remain unknown
    (``None``) and are never replaced with a default ``1.0``.
    """
    measured_quality = _measured_scores(rows, "data_quality_score")
    measured_confidence = _measured_scores(rows, "confidence")
    return {
        "source_field": "data_quality_score",
        "row_count": len(rows),
        "measured_row_count": len(measured_quality),
        "unmeasured_row_count": len(rows) - len(measured_quality),
        "minimum_measured_score": min(measured_quality) if measured_quality else None,
        "unavailable_reason": _unavailable_reason(
            rows, "data_quality_score", len(measured_quality)
        ),
        "confidence_measured_row_count": len(measured_confidence),
        "confidence_unmeasured_row_count": len(rows) - len(measured_confidence),
        "minimum_measured_confidence": (
            min(measured_confidence) if measured_confidence else None
        ),
        "confidence_unavailable_reason": _unavailable_reason(
            rows, "confidence", len(measured_confidence)
        ),
    }


def _temporal_receipt_evidence(temporal: TemporalValidationReport) -> dict[str, Any]:
    """Project the temporal report into the receipt; the full report is linked by digest."""

    def compact(entry: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in entry.items() if key not in {"evidence", "cohorts"}}

    return _json_safe_copy(
        {
            "passed": temporal.passed,
            # The holdout scores a refit on pre-cutoff rows, not the registered
            # artifact, which is trained on the whole snapshot afterwards.
            "evaluated_estimator": "pre_cutoff_refit",
            "algorithm": temporal.algorithm,
            "baseline_name": temporal.baseline_name,
            "cutoff": temporal.cutoff,
            "training_rows": temporal.training_rows,
            "holdout_rows": temporal.holdout_rows,
            "metrics": temporal.metrics,
            "baseline_metrics": temporal.baseline_metrics,
            "comparison": temporal.comparison,
            "segments": [compact(segment) for segment in temporal.segments],
            "excluded_segments": temporal.excluded_segments,
            "horizons": [
                {
                    **compact(horizon),
                    "non_comparable_cohorts": [
                        {
                            **({"tenant_id": cohort["tenant_id"]} if "tenant_id" in cohort else {}),
                            "segment_value": cohort["segment_value"],
                            "record_count": cohort["record_count"],
                            "reason": cohort["reason"],
                        }
                        for cohort in horizon["cohorts"]
                        if not cohort["comparable"]
                    ],
                }
                for horizon in temporal.horizons
            ],
            "failed_rules": temporal.failed_rules,
        }
    )


def _horizon_receipt_metrics(temporal: TemporalValidationReport) -> dict[str, dict[str, float]]:
    """Fill the receipt's horizon_metrics with the horizons that were scored."""
    return {
        str(horizon["horizon_weeks"]): {
            "record_count": float(horizon["record_count"]),
            **_numeric_metrics(horizon["metrics"]),
            **{
                f"baseline_{name}": value
                for name, value in _numeric_metrics(horizon["baseline_metrics"]).items()
            },
        }
        for horizon in temporal.horizons
        if "metrics" in horizon
    }


def _segment_validation(
    spec: ModelSpec,
    rows: Sequence[PreparedRow],
    labels: np.ndarray,
    predictions: np.ndarray,
    baseline_predictions: np.ndarray,
    lower: np.ndarray | None,
    upper: np.ndarray | None,
    *,
    baseline_lower: np.ndarray | None = None,
    baseline_upper: np.ndarray | None = None,
    candidate_interval_unavailable_reason: str = "prediction_interval_unavailable",
    baseline_interval_unavailable_reason: str = "baseline_prediction_interval_unavailable",
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...], tuple[str, ...]]:
    if not (len(rows) == labels.size == predictions.size == baseline_predictions.size):
        raise ModelReadyDataError("validation arrays have inconsistent shapes")
    indexes: dict[tuple[tuple[str, str], ...], list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        indexes[_segment_identity(spec, row)].append(index)
    segments: list[Mapping[str, Any]] = []
    excluded_segments: list[Mapping[str, Any]] = []
    failures: list[str] = []
    for identity, segment_indexes in sorted(indexes.items()):
        label = " ".join(f"{name}={value}" for name, value in identity)
        if len(segment_indexes) < spec.minimum_segment_rows:
            excluded_segments.append(
                {
                    **_segment_fields(identity),
                    "record_count": len(segment_indexes),
                    "minimum_segment_rows": spec.minimum_segment_rows,
                    "comparable": False,
                    "reason": "insufficient_segment_rows",
                }
            )
            continue
        evaluation = _evaluate_holdout_slice(
            spec,
            rows,
            segment_indexes,
            labels,
            predictions,
            baseline_predictions,
            lower,
            upper,
            baseline_lower=baseline_lower,
            baseline_upper=baseline_upper,
            candidate_interval_unavailable_reason=candidate_interval_unavailable_reason,
            baseline_interval_unavailable_reason=baseline_interval_unavailable_reason,
        )
        segments.append(
            {
                **_segment_fields(identity),
                **evaluation,
            }
        )
        candidate_metrics = evaluation["metrics"]
        candidate_normalized_mae = candidate_metrics["normalized_mae"]
        if candidate_normalized_mae is None:
            failures.append(
                f"{label} normalized_mae is unavailable "
                "due to zero actual denominator"
            )
        elif candidate_normalized_mae > spec.max_normalized_mae:
            failures.append(
                f"{label} normalized_mae "
                f"{candidate_normalized_mae:.6f} exceeds "
                f"{spec.max_normalized_mae:.6f}"
            )
    if not segments:
        failures.append(
            f"no {spec.segment_column} segment has at least "
            f"{spec.minimum_segment_rows} temporal holdout rows"
        )
    return tuple(segments), tuple(excluded_segments), tuple(failures)


def _regression_metrics(
    labels: np.ndarray,
    predictions: np.ndarray,
    lower: np.ndarray | None = None,
    upper: np.ndarray | None = None,
    *,
    interval_unavailable_reason: str = "prediction_interval_unavailable",
) -> tuple[dict[str, float | None], dict[str, Any]]:
    try:
        labels_arr = np.asarray(labels, dtype=float)
        predictions_arr = np.asarray(predictions, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ModelReadyDataError("validation arrays must contain finite values") from exc
    if labels_arr.shape != predictions_arr.shape:
        raise ModelReadyDataError("validation arrays have inconsistent shapes")
    if labels_arr.size == 0 or not (
        np.all(np.isfinite(labels_arr)) and np.all(np.isfinite(predictions_arr))
    ):
        raise ModelReadyDataError("validation arrays must contain finite values")

    record_count = int(labels_arr.size)
    errors = predictions_arr - labels_arr
    abs_error_sum = float(np.sum(np.abs(errors)))
    abs_actual_sum = float(np.sum(np.abs(labels_arr)))
    actual_sum = float(np.sum(labels_arr))
    prediction_sum = float(np.sum(predictions_arr))
    signed_error_sum = float(np.sum(errors))

    mae = float(abs_error_sum / record_count)
    rmse = float(np.sqrt(np.mean(np.square(errors))))
    bias = float(signed_error_sum / record_count)

    wape_available = abs_actual_sum > 0.0
    wape = float(abs_error_sum / abs_actual_sum) if wape_available else None
    wape_unavailable_reason = None if wape_available else "zero_actual_denominator"
    normalized_mae: float | None = None
    if wape_available:
        mean_abs_actual = float(np.mean(np.abs(labels_arr)))
        normalized_mae = float(mae / max(mean_abs_actual, 1e-9))

    p80_coverage: float | None = None
    interval_available = False
    interval_reason: str | None = interval_unavailable_reason
    interval_covered_count: int | None = None
    interval_evaluated_count = 0

    if lower is not None and upper is not None:
        try:
            lower_arr = np.asarray(lower, dtype=float)
            upper_arr = np.asarray(upper, dtype=float)
        except (TypeError, ValueError) as exc:
            raise ModelReadyDataError("prediction interval bounds must be numeric") from exc
        if lower_arr.shape != labels_arr.shape or upper_arr.shape != labels_arr.shape:
            raise ModelReadyDataError("validation arrays have inconsistent shapes")
        if not (np.all(np.isfinite(lower_arr)) and np.all(np.isfinite(upper_arr))):
            interval_reason = "non_finite_interval_bounds"
        elif bool(np.any(lower_arr > upper_arr)):
            interval_reason = "inverted_interval_bounds"
        else:
            interval_covered_count = int(
                np.sum((labels_arr >= lower_arr) & (labels_arr <= upper_arr))
            )
            interval_evaluated_count = record_count
            p80_coverage = float(interval_covered_count / interval_evaluated_count)
            interval_available = True
            interval_reason = None

    metrics: dict[str, float | None] = {
        "mae": mae,
        "wape": wape,
        "normalized_mae": normalized_mae,
        "bias": bias,
        "rmse": rmse,
        "p80_coverage": p80_coverage,
    }
    evidence = {
        "record_count": record_count,
        "abs_error_sum": abs_error_sum,
        "abs_actual_sum": abs_actual_sum,
        "actual_sum": actual_sum,
        "prediction_sum": prediction_sum,
        "signed_error_sum": signed_error_sum,
        "wape_available": wape_available,
        "wape_unavailable_reason": wape_unavailable_reason,
        "interval_available": interval_available,
        "interval_unavailable_reason": interval_reason,
        "interval_covered_count": interval_covered_count,
        "interval_evaluated_count": interval_evaluated_count,
    }
    return metrics, evidence


def _model_card(
    *,
    spec: ModelSpec,
    version: str,
    data_origin: str,
    dataset_snapshot_id: str,
    validation_run_id: str,
    temporal: TemporalValidationReport,
    metrics: Mapping[str, float | None],
    bounds: tuple[datetime, datetime],
) -> ModelCard:
    return ModelCard(
        model_name=spec.model_name,
        model_version=version,
        owner="ml-platform",
        risk_level=ModelRiskLevel(spec.risk_level),
        intended_use=spec.intended_use,
        not_intended_use=spec.not_intended_use,
        dataset_snapshot_id=dataset_snapshot_id,
        validation_run_id=validation_run_id,
        feature_set_id=spec.feature_set_id,
        label_set_id=spec.label_set_id,
        training_period=f"{bounds[0].isoformat()}/{bounds[1].isoformat()}",
        validation_period=(f"{temporal.cutoff}/{bounds[1].isoformat()}"),
        algorithm=spec.algorithm,
        baseline=temporal.baseline_name,
        metrics_summary=_numeric_metrics(metrics),
        segment_metrics=tuple(_json_safe_copy(segment) for segment in temporal.segments),
        calibration_summary=_json_safe_copy(
            {
                "temporal_holdout": True,
                "training_rows": temporal.training_rows,
                "holdout_rows": temporal.holdout_rows,
                "cutoff": temporal.cutoff,
                "baseline_name": temporal.baseline_name,
                "temporal_metrics": dict(temporal.metrics),
                "baseline_metrics": dict(temporal.baseline_metrics),
                "evaluation_evidence": dict(temporal.evaluation_evidence),
                "comparison": dict(temporal.comparison),
                "evaluated_segment_count": len(temporal.segments),
                "excluded_segment_count": len(temporal.excluded_segments),
                "excluded_segments": [dict(segment) for segment in temporal.excluded_segments],
            }
        ),
        explainability_method="model-native-feature-attribution",
        limitations=(
            "Only approved canonical model-ready rows inside the bounded snapshot are represented",
            "Predictions require human review in the consuming workflow",
            *((_SIMULATED_LIMITATION,) if data_origin == "SIMULATED" else ()),
        ),
        known_biases=("Segments below the configured minimum sample size are not promotable",),
        privacy_review="PASSED",
        security_review="PASSED",
        release_status="DEV",
        rollback_conditions=(
            f"normalized_mae > {spec.max_normalized_mae}",
            f"p80_coverage < {spec.min_p80_coverage}",
            "artifact or dataset lineage verification failure",
        ),
        approvals=(),
    )


def _snapshot_payload(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return b"\n".join(_canonical_json(row) for row in rows) + b"\n"


def _content_snapshot_id(payload: bytes) -> str:
    """Bind the snapshot id to every stored value, labels and features included.

    The shared default id covers lineage and timestamps only, so a corrected or
    broken reload of the same sources would overwrite the earlier snapshot.
    """
    return f"ds_{compute_content_digest(payload).removeprefix('sha256:')[:32]}"


def _canonical_json(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
        allow_nan=False,
    ).encode()


def _json_default(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def _timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min, tzinfo=UTC)
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _label_maturity_time(temporal_value: datetime) -> datetime:
    return datetime.combine(
        temporal_value.date() + timedelta(days=1),
        time.min,
        tzinfo=UTC,
    )


def _feature_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _reject_nonproduction_source_markers(row: Mapping[str, Any]) -> None:
    for field_name in ("view_name", "view_version", "source_snapshot_ids", "exclusion_reason"):
        value = str(row.get(field_name, "")).lower()
        if any(marker in value for marker in _BLOCKED_SOURCE_MARKERS):
            raise ModelReadyDataError(
                f"model-ready row contains blocked source marker in {field_name}"
            )


def _promotion_idempotency_key(
    *,
    model_name: str,
    version: str,
    approval_id: str,
) -> str:
    """Deterministic approval-bound release idempotency key.

    Derived only from the approved release identity, so a lost-response retry
    of the same approval always resolves to the same durable saga while a
    different approval can never collide with it.
    """

    material = _canonical_json(
        {
            "approval_id": approval_id,
            "model_name": model_name,
            "version": version,
        }
    )
    digest = compute_content_digest(material).removeprefix("sha256:")
    return f"model-promotion-{digest}"


def _read_approval(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelTrainingConfigurationError("approval file must be readable JSON") from exc
    if not isinstance(payload, dict):
        raise ModelTrainingConfigurationError("approval file must contain a JSON object")
    return payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ODay Plus bounded production model training and release"
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    inventory = subcommands.add_parser(
        "inventory",
        help="dry-run canonical view/label/row readiness without mutation",
    )
    inventory.add_argument("--model", choices=(*MODEL_SPECS, "all"), default="all")

    train = subcommands.add_parser("train", help="snapshot, train, validate, and register DEV")
    train.add_argument("--model", choices=MODEL_SPECS, required=True)
    train.add_argument("--version", required=True)
    train.add_argument("--start", required=True)
    train.add_argument("--end", required=True)
    train.add_argument("--max-rows", type=int, default=100_000)
    train.add_argument(
        "--data-origin",
        choices=_DATA_ORIGINS,
        required=True,
        help="whether the training rows are real or simulated; recorded with the candidate",
    )

    promote = subcommands.add_parser(
        "promote",
        help="promote an already registered candidate using an independent approval",
    )
    promote.add_argument("--model", choices=MODEL_SPECS, required=True)
    promote.add_argument("--version", required=True)
    promote.add_argument("--approval-file", type=Path, required=True)
    promote.add_argument("--rollback-target")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    resource_builder: Callable[
        [ProductionTrainingSettings],
        ProductionResources,
    ] = build_production_resources,
) -> int:
    args = _parser().parse_args(argv)
    resources: ProductionResources | None = None
    try:
        settings = ProductionTrainingSettings.from_environment()
        resources = resource_builder(settings)
        if args.command == "inventory":
            keys = MODEL_SPECS if args.model == "all" else (args.model,)
            result = [resources.application.inventory(MODEL_SPECS[key]) for key in keys]
            print(
                json.dumps(
                    {
                        "status": "ready"
                        if all(item["trainable"] for item in result)
                        else "not-ready",
                        "dry_run": True,
                        "runtime": settings.redacted_summary(),
                        "models": result,
                    },
                    sort_keys=True,
                )
            )
            return 0 if all(item["trainable"] for item in result) else 2
        spec = MODEL_SPECS[args.model]
        if args.command == "train":
            bounds = DataBounds.parse(
                start=args.start,
                end=args.end,
                max_rows=args.max_rows,
            )
            print(
                json.dumps(
                    resources.application.train(
                        spec=spec,
                        version=args.version,
                        bounds=bounds,
                        data_origin=args.data_origin,
                    ).to_dict(),
                    sort_keys=True,
                )
            )
            return 0
        print(
            json.dumps(
                resources.application.promote(
                    spec=spec,
                    version=args.version,
                    approval_payload=_read_approval(args.approval_file),
                    rollback_target=args.rollback_target,
                ),
                sort_keys=True,
            )
        )
        return 0
    except (
        ModelTrainingConfigurationError,
        ModelReadyDataError,
        ValueError,
    ) as exc:
        print(
            json.dumps(
                {
                    "status": "failed-closed",
                    "error": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if resources is not None:
            resources.close()


if __name__ == "__main__":
    raise SystemExit(main())
