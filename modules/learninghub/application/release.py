from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from math import isfinite
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from shared.governance.decision_policy import DecisionPolicy

from models.model_ready.contracts import (
    MODEL_SPECS,
    blocked_release_message,
    release_evidence_gaps,
)
from models.shared_ml import (
    ArtifactKind,
    ArtifactStore,
    FeatureDefinition,
    FeatureSet,
    InMemoryArtifactStore,
    LabelDefinition,
    LabelSet,
    LocalModelArtifactStore,
    SegmentMetricThreshold,
)
from models.shared_ml.artifact_store import (
    ArtifactRecord,
    compute_content_digest,
    make_artifact_id,
)
from models.shared_ml.backtest import (
    backtest_receipts_match,
    enforce_backtest_receipt_horizon_rules,
)
from models.shared_ml.model_card import ModelCard
from models.shared_ml.registry import ModelAlias, ModelRegistryError, ModelStage, ModelVersion
from models.shared_ml.validation import (
    MetricThreshold,
    SegmentMetric,
    ValidationRun,
    ValidationStatus,
    effective_thresholds,
    validate_model_candidate,
)
from modules.learninghub.application.monitor import (
    MonitorStatus,
    RecommendedAction,
    ReleaseMonitorAssessment,
    evaluate_guardrails,
    utcnow,
)
from modules.learninghub.domain import (
    BacktestReceipt,
    DatasetSnapshot,
    DqTriageRecord,
    InferenceComparison,
    InferenceComparisonMode,
    InferenceDelta,
    InferencePrediction,
    MonitoringBreach,
    MonitoringEvaluation,
    MonitoringSignalType,
    RetrainingRequest,
    build_dataset_snapshot,
    evaluate_backtest_run,
)
from modules.learninghub.infrastructure import (
    EvidentlyDriftMonitor,
    InMemoryLearningHubRepository,
    LearningHubRepository,
    MlflowRegistryAdapter,
    ModelReleaseSaga,
    ReleaseSagaState,
)
from modules.learninghub.infrastructure.mlflow_adapter import (
    MlflowAliasSynchronizationError,
)
from modules.learninghub.infrastructure.repositories import (
    LearningHubReleaseConflict,
    LearningHubReleaseFenced,
    assert_release_saga_fence,
    assert_validation_run_binding,
    validation_runs_match,
)
from modules.learninghub.runtime import (
    LearningHubRuntimeConfigurationError,
    learninghub_production_required,
)
from shared.audit import AuditEvent, AuditRecorder, InMemoryAuditLog


class LearningHubError(ValueError):
    pass


class LearningHubSelfReviewError(LearningHubError):
    """The shared approval policy rejected self-review (HTTP 403)."""


class LearningHubConflictError(LearningHubError):
    """A governed command lost a concurrency boundary (HTTP 409).

    Raised when the compare-and-set release revision is stale, another release
    is already active for the model, an idempotency key is replayed with a
    different command, or a fenced-out worker tried to keep writing.
    """


class LearningHubPreconditionRequiredError(LearningHubError):
    """A governed command omitted a mandatory precondition (HTTP 428).

    Release commands must bind an expected release revision and an idempotency
    key. A caller that sends neither has no safe retry semantics, so the command
    is rejected before any state is touched.
    """


# A release execution lease is held while a worker drives a saga. Recovery only
# takes a saga over once the lease expires, which is what keeps startup or
# operator recovery from compensating a release another live worker is running.
DEFAULT_RELEASE_LEASE_SECONDS = 300.0

# Roles that may carry a release approval, mirroring the approval-document
# contract enforced by ``product_ops/modeling/contracts.require_approval_document``.
_GOVERNANCE_APPROVAL_ROLES = frozenset({"model-review-board", "model-risk-owner"})
_SHADOW_AUTOMATED_APPROVAL_ROLE = "automated-validation-gate"

_BACKTEST_RECEIPT_EVENT_TYPE = "learninghub.backtest_receipt.v1"


class ReleaseType(StrEnum):
    SHADOW = "SHADOW"
    CANARY = "CANARY"
    FULL = "FULL"
    ROLLBACK = "ROLLBACK"


@dataclass(frozen=True)
class ModelReleaseDecision:
    release_id: str
    model_name: str
    from_version: str | None
    to_version: str
    release_type: ReleaseType
    reason: str
    approval_id: str
    rollback_target: str | None
    monitoring_window: str
    success_criteria: tuple[str, ...]
    fail_criteria: tuple[str, ...]
    affected_modules: tuple[str, ...] = ()
    requested_by: str = "system"
    approved_by: str = "model-review-board"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    audit_event_id: str | None = None
    dataset_snapshot_id: str | None = None
    feature_schema_version: str | None = None
    label_version: str | None = None
    model_card_checksum: str | None = None
    model_artifact_uri: str | None = None
    release_revision: int | None = None
    idempotency_key: str | None = None
    scope: str = "global"
    backtest_receipt_id: str | None = None
    # Server-recorded after the real alias/governance execution succeeded.
    # Legacy decisions have no execution anchor and remain unbound to a window.
    executed_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "model_name": self.model_name,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "release_type": self.release_type.value,
            "reason": self.reason,
            "approval_id": self.approval_id,
            "rollback_target": self.rollback_target,
            "monitoring_window": self.monitoring_window,
            "success_criteria": list(self.success_criteria),
            "fail_criteria": list(self.fail_criteria),
            "affected_modules": list(self.affected_modules),
            "requested_by": self.requested_by,
            "approved_by": self.approved_by,
            "created_at": self.created_at.isoformat(),
            "audit_event_id": self.audit_event_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "feature_schema_version": self.feature_schema_version,
            "label_version": self.label_version,
            "model_card_checksum": self.model_card_checksum,
            "model_artifact_uri": self.model_artifact_uri,
            "release_revision": self.release_revision,
            "idempotency_key": self.idempotency_key,
            "scope": self.scope,
            "backtest_receipt_id": self.backtest_receipt_id,
            **({"executed_at": self.executed_at.isoformat()} if self.executed_at is not None else {}),
        }


@dataclass(frozen=True)
class AliasReconciliationReceipt:
    release_id: str
    model_name: str
    alias: ModelAlias
    authority: str
    resolved_version: str | None
    reason: str
    requested_by: str
    audit_event_id: str
    release_revision: int
    idempotency_key: str
    scope: str = "global"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class _RegistrationScope:
    """What one registration may leave behind outside its own transaction.

    Snapshots are taken under the model writer key before the first write and
    keep the first value seen, so several registrations inside one guard undo
    to the state before all of them.
    """

    versions: dict[str, ModelVersion | None] = field(default_factory=dict)
    cards: dict[str, ModelCard | None] = field(default_factory=dict)
    aliases: dict[ModelAlias, str | None] = field(default_factory=dict)
    artifacts: dict[str, ArtifactRecord | None] = field(default_factory=dict)
    remote_versions: set[str] = field(default_factory=set)


class LearningHubService:
    def __init__(
        self,
        *,
        repository: LearningHubRepository | None = None,
        registry: MlflowRegistryAdapter | None = None,
        audit_log: AuditRecorder | None = None,
        artifact_store: ArtifactStore | LocalModelArtifactStore | None = None,
        runtime_mode: str | None = None,
        recover_on_startup: bool = True,
        worker_id: str | None = None,
        release_lease_seconds: float = DEFAULT_RELEASE_LEASE_SECONDS,
        prediction_drift_monitor: EvidentlyDriftMonitor | None = None,
        feature_flags: Any | None = None,
        job_queue: Any | None = None,
    ) -> None:
        self.worker_id = worker_id or f"learninghub-worker-{uuid4()}"
        self._registrations = threading.local()
        self.feature_flags = feature_flags
        self.job_queue = job_queue
        self.release_lease_seconds = float(release_lease_seconds)
        self.prediction_drift_monitor = prediction_drift_monitor or EvidentlyDriftMonitor()
        self.production_required = learninghub_production_required(runtime_mode)
        if self.production_required and (
            repository is None or isinstance(repository, InMemoryLearningHubRepository)
        ):
            raise LearningHubRuntimeConfigurationError(
                "Learning Hub production requires an injected durable repository"
            )
        if self.production_required and (
            audit_log is None or isinstance(audit_log, InMemoryAuditLog)
        ):
            raise LearningHubRuntimeConfigurationError(
                "Learning Hub production requires an injected durable audit log"
            )
        if self.production_required and (
            artifact_store is None
            or isinstance(
                artifact_store,
                (InMemoryArtifactStore, LocalModelArtifactStore),
            )
        ):
            raise LearningHubRuntimeConfigurationError(
                "Learning Hub production requires an injected durable artifact store"
            )
        self.repository = repository or InMemoryLearningHubRepository()
        self.registry = registry or MlflowRegistryAdapter(
            self.repository,
            runtime_mode=runtime_mode,
        )
        if self.production_required:
            self.registry.require_production_binding()
        self.audit_log = audit_log or InMemoryAuditLog()
        self.artifact_store = artifact_store or LocalModelArtifactStore()
        if self.production_required and recover_on_startup:
            self.recover_incomplete_releases(
                requested_by="release-startup-recovery",
            )

    def register_dataset_snapshot(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        dataset_snapshot_id: str | None = None,
        require_training_eligible: bool = True,
        feature_set_id: str | None = None,
        label_set_id: str | None = None,
    ) -> DatasetSnapshot:
        if feature_set_id:
            feature_set = self.repository.get_feature_set(feature_set_id)
            if feature_set is None:
                raise LearningHubError(f"unknown feature set {feature_set_id}")
            allowed_features = set()
            for f in feature_set.features:
                name = f.split("@")[0] if "@" in f else f
                allowed_features.add(name)
            for f in feature_set.features:
                name = f.split("@")[0] if "@" in f else f
                version = f.split("@")[1] if "@" in f else None
                feat_def = self.repository.get_feature(name, version)
                if feat_def and feat_def.status == "BLOCKED":
                    raise LearningHubError(f"feature {name} is BLOCKED and cannot be used")
        else:
            allowed_features = None

        if label_set_id:
            label_set = self.repository.get_label_set(label_set_id)
            if label_set is None:
                raise LearningHubError(f"unknown label set {label_set_id}")
            allowed_labels = set()
            for lbl in label_set.labels:
                name = lbl.split("@")[0] if "@" in lbl else lbl
                allowed_labels.add(name)
            for lbl in label_set.labels:
                name = lbl.split("@")[0] if "@" in lbl else lbl
                version = lbl.split("@")[1] if "@" in lbl else None
                lbl_def = self.repository.get_label(name, version)
                if lbl_def and lbl_def.status == "BLOCKED":
                    raise LearningHubError(f"label {name} is BLOCKED and cannot be used")
        else:
            allowed_labels = None

        system_features = {"event_time", "observation_time", "available_from", "available_to"}
        for row in rows:
            row_features = row.get("features", {})
            for key in row_features:
                if key in system_features:
                    continue
                if allowed_features is not None and key not in allowed_features:
                    raise LearningHubError(
                        f"feature {key} in dataset is not allowed by feature set {feature_set_id}"
                    )

            row_labels = row.get("labels", {})
            for key in row_labels:
                if allowed_labels is not None and key not in allowed_labels:
                    raise LearningHubError(
                        f"label {key} in dataset is not allowed by label set {label_set_id}"
                    )

        snapshot = build_dataset_snapshot(
            rows,
            dataset_snapshot_id=dataset_snapshot_id,
            require_training_eligible=require_training_eligible,
            feature_set_id=feature_set_id,
            label_set_id=label_set_id,
        )
        return self.repository.save_dataset_snapshot(snapshot)

    def record_dq_triage(
        self,
        *,
        dataset_snapshot_id: str,
        action: str,
        rationale: str,
        actor: str,
        correlation_id: str | None = None,
    ) -> DqTriageRecord:
        if not dataset_snapshot_id or not dataset_snapshot_id.strip():
            raise ValueError("dataset_snapshot_id is required")
        if not action or not action.strip():
            raise ValueError("action is required for DQ triage")
        if not rationale or not rationale.strip():
            raise ValueError("rationale is required for DQ triage")
        if not actor or not actor.strip():
            raise ValueError("actor is required for DQ triage")

        snapshot = self.repository.get_dataset_snapshot(dataset_snapshot_id)
        if snapshot is None:
            raise ValueError(f"unknown dataset snapshot {dataset_snapshot_id}")

        triage_id = f"dq_triage_{uuid4().hex[:12]}"
        triage_time = datetime.now(UTC)
        event = self.audit_log.record(
            AuditEvent(
                event_type="learninghub.dq_triage_recorded.v1",
                actor=actor.strip(),
                action="record_dq_triage",
                resource=f"learninghub/dataset-snapshots/{dataset_snapshot_id}/triage",
                outcome="accepted",
                correlation_id=correlation_id or f"corr_{triage_id}",
                metadata={
                    "triage_id": triage_id,
                    "action": action.strip(),
                    "rationale": rationale.strip(),
                    "time": triage_time.isoformat(),
                },
            )
        )
        record = DqTriageRecord(
            triage_id=triage_id,
            dataset_snapshot_id=dataset_snapshot_id,
            action=action.strip(),
            actor=actor.strip(),
            rationale=rationale.strip(),
            time=triage_time,
            audit_event_id=event.event_id,
        )
        saved = self.repository.save_dq_triage(record)
        return saved

    def validate_candidate(
        self,
        *,
        model_name: str,
        model_version: str,
        dataset_snapshot_id: str,
        metrics: Mapping[str, float],
        baseline_metrics: Mapping[str, float],
        thresholds: Sequence[MetricThreshold],
        segment_metrics: Sequence[SegmentMetric] = (),
        segment_thresholds: Sequence[SegmentMetricThreshold] = (),
        baseline_segment_metrics: Sequence[SegmentMetric] = (),
        calibration_summary: Mapping[str, Any] | None = None,
        min_training_records: int = 1,
        decision_policy: DecisionPolicy | None = None,
    ) -> ValidationRun:
        snapshot = self.repository.get_dataset_snapshot(dataset_snapshot_id)
        if snapshot is None:
            raise LearningHubError(f"unknown dataset snapshot {dataset_snapshot_id}")
        validation_run = validate_model_candidate(
            model_name=model_name,
            model_version=model_version,
            dataset_snapshot=snapshot,
            metrics=metrics,
            baseline_metrics=baseline_metrics,
            thresholds=thresholds,
            segment_metrics=segment_metrics,
            segment_thresholds=segment_thresholds,
            baseline_segment_metrics=baseline_segment_metrics,
            calibration_summary=calibration_summary,
            min_training_records=min_training_records,
            decision_policy=decision_policy,
        )
        try:
            return self.repository.save_validation_run(validation_run)
        except LearningHubReleaseConflict as exc:
            raise LearningHubConflictError(str(exc)) from exc

    @staticmethod
    def _assert_validation_binding(
        *,
        model_version: ModelVersion,
        model_card: ModelCard,
        validation_run: ValidationRun,
    ) -> None:
        if model_card.model_name != model_version.model_name:
            raise LearningHubError(
                f"model card model name {model_card.model_name!r} does not match "
                f"model version {model_version.model_name!r}"
            )
        if model_card.model_version != model_version.version:
            raise LearningHubError(
                f"model card version {model_card.model_version!r} does not match "
                f"model version {model_version.version!r}"
            )
        if model_card.dataset_snapshot_id != model_version.dataset_snapshot_id:
            raise LearningHubError("model card dataset does not match model version")
        if model_card.validation_run_id != validation_run.validation_run_id:
            raise LearningHubError("model card validation run does not match")
        if validation_run.model_name != model_version.model_name:
            raise LearningHubError(
                f"validation run model name {validation_run.model_name!r} does not match "
                f"model version {model_version.model_name!r}"
            )
        if validation_run.model_version != model_version.version:
            raise LearningHubError(
                f"validation run version {validation_run.model_version!r} does not match "
                f"model version {model_version.version!r}"
            )
        if validation_run.dataset_snapshot_id != model_version.dataset_snapshot_id:
            raise LearningHubError("validation run dataset does not match model version")

    def register_model_version(
        self,
        *,
        model_version: ModelVersion,
        model_card: ModelCard,
        validation_run: ValidationRun,
    ) -> ModelVersion:
        if self.production_required:
            self.registry.validate_production_model_version(model_version)
        self._assert_validation_binding(
            model_version=model_version,
            model_card=model_card,
            validation_run=validation_run,
        )
        model_name, version = model_version.model_name, model_version.version
        try:
            with self.registration_guard(model_name):
                scope = self._active_registration(model_name)
                with self.repository.validation_run_guard(
                    model_name, validation_run.validation_run_id
                ):
                    existing = self.repository.get_validation_run(
                        validation_run.validation_run_id
                    )
                    assert_validation_run_binding(existing, validation_run)
                    if existing is not None and not validation_runs_match(
                        existing, validation_run
                    ):
                        raise LearningHubConflictError(
                            f"validation run {validation_run.validation_run_id!r} already "
                            "registered with different evidence"
                        )
                    prior_version = self.repository.get_model_version(model_name, version)
                    if version not in scope.versions:
                        scope.versions[version] = prior_version
                        scope.cards[version] = self.repository.get_model_card(
                            model_name, version
                        )
                    for alias in model_version.aliases:
                        if alias not in scope.aliases:
                            current = self.repository.get_alias(model_name, alias)
                            scope.aliases[alias] = (
                                current.version if current is not None else None
                            )
                    if prior_version is not None:
                        # Refuse changed artifact or run lineage before any write.
                        remote = self.registry._find_model_version(model_name, version)
                        if remote is not None:
                            self.registry._assert_immutable_lineage(remote, model_version)
                    self.track_registration_artifact(
                        model_name=model_name, version=version, kind=ArtifactKind.MODEL_CARD
                    )
                    self._store_model_card_artifact(model_version, model_card)
                    if existing is None:
                        self.repository.save_validation_run(validation_run)
                    self.repository.save_model_card(model_card)
                    # Last: MLflow is outside the transaction, so the guard
                    # undoes it only after the durable writes have rolled back.
                    scope.remote_versions.add(version)
                    return self.registry.register_model_version(model_version)
        except LearningHubReleaseConflict as exc:
            raise LearningHubConflictError(str(exc)) from exc

    @contextmanager
    def registration_guard(self, model_name: str) -> Iterator[None]:
        """Serialize one registration and undo what it left behind if it fails.

        Durable writes, a caller's artifact and validation run included, share
        one model writer transaction. MLflow is outside it, and an aborted
        PostgreSQL transaction refuses every further statement, the writer key
        included. So a failed attempt first lets that transaction roll back and
        end, and only then restores artifact slots and the remote tags, stage
        and aliases under a new writer transaction. The process writer lock is
        held from the first read until that restore is done. A registration
        nested in an active guard for the same model joins it. Callers must
        not hold a transaction of their own around the guard.
        """
        scopes = self._registration_scopes()
        if model_name in scopes:
            yield
            return
        scope = _RegistrationScope()
        scopes[model_name] = scope
        try:
            with self.repository.release_execution_guard(model_name):
                try:
                    with self.repository.release_recovery_guard(model_name):
                        yield
                except BaseException as exc:
                    errors = self._undo_failed_registration(model_name, scope)
                    if errors:
                        raise LearningHubError(
                            f"registration of {model_name}:"
                            f"{','.join(sorted(scope.versions)) or '-'} failed and "
                            "restoring the previous registration is incomplete: "
                            + "; ".join(errors)
                        ) from exc
                    raise
        finally:
            scopes.pop(model_name, None)

    def track_registration_artifact(self, *, model_name: str, version: str, kind: str) -> None:
        """Remember an artifact slot so a failed registration puts it back.

        A slot holds one current artifact per kind, and registry evidence lists
        it next to the registered version. A refused replacement must not stay
        there, nor a slot the version never had. Call inside
        ``registration_guard`` before writing the slot.
        """
        scope = self._active_registration(model_name)
        if isinstance(self.artifact_store, LocalModelArtifactStore):
            return
        artifact_id = make_artifact_id(model_name, version, str(kind))
        if artifact_id not in scope.artifacts:
            scope.artifacts[artifact_id] = self.artifact_store.get_artifact(artifact_id)

    def _registration_scopes(self) -> dict[str, _RegistrationScope]:
        scopes = getattr(self._registrations, "scopes", None)
        if scopes is None:
            scopes = self._registrations.scopes = {}
        return scopes

    def _active_registration(self, model_name: str) -> _RegistrationScope:
        scope = self._registration_scopes().get(model_name)
        if scope is None:
            raise LearningHubError(
                f"registration writes for {model_name} must run inside registration_guard"
            )
        return scope

    def _undo_failed_registration(
        self, model_name: str, scope: _RegistrationScope
    ) -> list[str]:
        """Restore what a failed registration changed outside its transaction.

        Runs after that transaction has ended. A durable repository rolled its
        writes back already; if it now differs from the snapshots, another
        process committed in between and the remote state is its to keep.
        """
        errors: list[str] = []
        try:
            with self.repository.release_recovery_guard(model_name):
                for artifact_id, record in scope.artifacts.items():
                    try:
                        if self.artifact_store.get_artifact(artifact_id) != record:
                            self.artifact_store.restore_artifact(artifact_id, record)
                    except Exception as exc:
                        errors.append(f"artifact:{artifact_id}={type(exc).__name__}: {exc}")
                if self._durable_engine(self.repository) is not None:
                    moved = [
                        f"version:{version}"
                        for version, prior in scope.versions.items()
                        if self.repository.get_model_version(model_name, version) != prior
                    ] + [
                        f"alias:{alias.value}"
                        for alias, prior in scope.aliases.items()
                        if getattr(self.repository.get_alias(model_name, alias), "version", None)
                        != prior
                    ]
                    if moved:
                        errors.append(
                            "another writer changed " + ", ".join(moved)
                            + " before the remote state was restored; reconcile the registry"
                        )
                        return errors
                else:
                    for card in scope.cards.values():
                        if card is not None:
                            try:
                                self.repository.save_model_card(card)
                            except Exception as exc:
                                errors.append(f"model-card={type(exc).__name__}: {exc}")
                if isinstance(self.artifact_store, LocalModelArtifactStore):
                    for version, card in scope.cards.items():
                        prior = scope.versions[version]
                        if card is not None and prior is not None:
                            try:
                                self._store_model_card_artifact(prior, card)
                            except Exception as exc:
                                errors.append(
                                    f"model-card-artifact={type(exc).__name__}: {exc}"
                                )
                if scope.remote_versions:
                    errors += self._restore_release_state(
                        model_name=model_name,
                        versions=tuple(
                            prior
                            for version, prior in scope.versions.items()
                            if version in scope.remote_versions and prior is not None
                        ),
                        aliases=scope.aliases,
                    )
        except Exception as exc:
            errors.append(f"writer-guard={type(exc).__name__}: {exc}")
        return errors

    @staticmethod
    def _durable_engine(owner: Any) -> Any | None:
        return getattr(getattr(owner, "_store", None), "engine", None)

    def _store_model_card_artifact(
        self, model_version: ModelVersion, model_card: ModelCard
    ) -> None:
        if isinstance(self.artifact_store, LocalModelArtifactStore):
            self.artifact_store.save_model_card(
                model_card,
                artifact_uri=model_version.artifact_uri,
            )
            return
        card_bytes = json.dumps(
            model_card.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
        record = self.artifact_store.put_artifact(
            model_name=model_version.model_name,
            version=model_version.version,
            kind=ArtifactKind.MODEL_CARD,
            data=card_bytes,
            content_type="application/json",
            metadata={
                "dataset_snapshot_id": model_version.dataset_snapshot_id,
                "validation_run_id": model_card.validation_run_id,
            },
        )
        if not self.artifact_store.verify(record.artifact_id):
            raise LearningHubError("model card artifact verification failed")

    def register_backtest_receipt(
        self,
        receipt: BacktestReceipt,
    ) -> BacktestReceipt:
        if not receipt.model_name or not receipt.model_version:
            raise LearningHubError("backtest receipt requires model_name and model_version")
        if not receipt.dataset_snapshot_id:
            raise LearningHubError("backtest receipt requires dataset_snapshot_id")
        if not receipt.code_version:
            raise LearningHubError("backtest receipt requires code_version")
        if not receipt.decision_policy_version_id:
            raise LearningHubError("backtest receipt requires decision_policy_version_id")

        # BacktestReceipt.__post_init__ deep-copies nested inputs and applies the
        # shared horizon rules, so validation, audit, storage and the returned
        # value all derive from this private snapshot, never the caller's object.
        receipt = replace(receipt)
        # Share the model writer key with release execution, including audit:
        # a completed registration must never slip between the gate and aliases.
        # Receipt IDs are global, so the ID is reserved across models as well.
        with self.repository.backtest_receipt_guard(receipt.model_name, receipt.receipt_id):
            existing = self.repository.get_backtest_receipt_by_id(receipt.receipt_id)
            if existing is not None:
                # Replaying a historical receipt must not move the latest pointer
                # (re-promoting a superseded pass) or record another audit event.
                if receipt.audit_event_id is None:
                    receipt = replace(receipt, audit_event_id=existing.audit_event_id)
                # Compare raw evidence: the JSON form folds NaN and infinities
                # together, and durable readback does not keep NaN identity.
                if not backtest_receipts_match(receipt, existing):
                    raise LearningHubConflictError(
                        f"backtest receipt {receipt.receipt_id!r} already registered with different evidence"
                    )
                return replace(existing)
            # Earlier storage could overwrite a registered receipt's only row.
            # Registration alone assigns an audit identity, so a receipt that
            # carries one, or whose ID has a registration event, is history and
            # not a new backtest. Its stored evidence is gone, so refuse it
            # instead of making it the latest evidence again.
            if receipt.audit_event_id is not None or any(
                event.event_type == _BACKTEST_RECEIPT_EVENT_TYPE
                for event in self.audit_log.list_events(correlation_id=receipt.receipt_id)
            ):
                raise LearningHubConflictError(
                    f"backtest receipt {receipt.receipt_id!r} was already registered but its "
                    "stored evidence is unavailable; run a new backtest with a new receipt ID"
                )
            audit_event = AuditEvent(
                event_type=_BACKTEST_RECEIPT_EVENT_TYPE,
                actor=receipt.requested_by,
                action="register_backtest_receipt",
                resource=f"model/{receipt.model_name}:{receipt.model_version}",
                outcome=receipt.status.value.lower(),
                correlation_id=receipt.receipt_id,
                metadata=receipt.to_dict(),
            )
            saved = self.repository.save_backtest_receipt(
                replace(receipt, audit_event_id=audit_event.event_id)
            )
            # Record last: the WORM copy cannot be rolled back, so nothing that
            # can still fail may follow it before the guard commits.
            self.audit_log.record(audit_event)
            return replace(saved)

    def evaluate_backtest(
        self,
        *,
        model_name: str,
        model_version: str,
        dataset_snapshot_id: str,
        code_version: str,
        metrics: Mapping[str, float],
        baseline_metrics: Mapping[str, float] | None = None,
        thresholds: Sequence[MetricThreshold] = (),
        decision_policy: DecisionPolicy | None = None,
        horizon_metrics: Mapping[str | int, Mapping[str, float]] | None = None,
        calibration_summary: Mapping[str, Any] | None = None,
        requested_by: str = "system",
        receipt_id: str | None = None,
        report_artifact_uri: str | None = None,
        report_sha256: str | None = None,
    ) -> BacktestReceipt:
        snapshot = self.repository.get_dataset_snapshot(dataset_snapshot_id)
        if snapshot is None:
            raise LearningHubError(f"unknown dataset snapshot {dataset_snapshot_id}")
        if decision_policy is None:
            raise LearningHubError("backtest evaluation requires a resolved DecisionPolicy")

        receipt = evaluate_backtest_run(
            model_name=model_name,
            model_version=model_version,
            dataset_snapshot_id=dataset_snapshot_id,
            code_version=code_version,
            metrics=metrics,
            baseline_metrics=baseline_metrics or {},
            thresholds=thresholds,
            decision_policy=decision_policy,
            horizon_metrics=horizon_metrics,
            calibration_summary=calibration_summary,
            requested_by=requested_by,
            receipt_id=receipt_id,
            report_artifact_uri=report_artifact_uri,
            report_sha256=report_sha256,
        )
        return self.register_backtest_receipt(receipt)

    def _require_production_release_flag(self, release_type: ReleaseType) -> None:
        if release_type not in {ReleaseType.FULL, ReleaseType.CANARY}:
            return
        from shared.infrastructure.persistence.feature_flags import require_operation_feature_flag

        require_operation_feature_flag("high_risk.model.publish",
            owner=self.feature_flags,
            engine=self._durable_engine(self.repository),
            queue=self.job_queue, durable_required=self.production_required)

    def request_release(
        self,
        *,
        model_name: str,
        version: str,
        release_type: ReleaseType,
        reason: str,
        approval_id: str,
        rollback_target: str | None,
        monitoring_window: str,
        success_criteria: Sequence[str],
        fail_criteria: Sequence[str],
        affected_modules: Sequence[str] = (),
        requested_by: str = "system",
        approved_by: str = "model-review-board",
        correlation_id: str = "learninghub-release",
        expected_release_revision: int,
        idempotency_key: str,
        approval_sha256: str | None = None,
        release_scope: str = "global",
        tenant_id: str | None = None,
    ) -> ModelReleaseDecision:
        self._assert_global_release_scope(
            release_scope=release_scope,
            tenant_id=tenant_id,
        )
        if not idempotency_key.strip():
            raise LearningHubPreconditionRequiredError("release requires idempotency_key")
        command = {
            "model_name": model_name,
            "version": version,
            "release_type": release_type.value,
            "reason": reason,
            "approval_id": approval_id,
            "rollback_target": rollback_target,
            "monitoring_window": monitoring_window,
            "success_criteria": list(success_criteria),
            "fail_criteria": list(fail_criteria),
            "affected_modules": list(affected_modules),
            "requested_by": requested_by,
            "approved_by": approved_by,
            "correlation_id": correlation_id,
            "expected_release_revision": expected_release_revision,
            "approval_sha256": approval_sha256,
            "release_scope": release_scope,
        }
        request_fingerprint = _release_request_fingerprint(command)
        replay = self._resolve_idempotent_replay(
            model_name=model_name,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        if replay is not None:
            if isinstance(replay, ModelReleaseDecision):
                return replay
            raise LearningHubConflictError(
                f"release {replay.release_id} is {replay.state.value}; "
                "operator recovery is required before retry"
            )

        model_version = self._require_model_version(model_name, version)
        model_card = self._require_model_card(model_name, version)
        validation_run = self._require_validation_run(model_card.validation_run_id)
        self._assert_release_gate(
            model_version=model_version,
            model_card=model_card,
            validation_run=validation_run,
            release_type=release_type,
            approval_id=approval_id,
            rollback_target=rollback_target,
            requested_by=requested_by,
            approved_by=approved_by,
        )

        self._require_production_release_flag(release_type)
        try:
            with self.repository.release_guard(
                model_name,
                expected_revision=expected_release_revision,
            ) as release_revision:
                existing = self.repository.get_release_saga_by_idempotency(
                    model_name,
                    idempotency_key,
                )
                if existing is not None:
                    replay = self._assert_idempotency_fingerprint(
                        existing,
                        request_fingerprint,
                    )
                    if isinstance(replay, ModelReleaseDecision):
                        return replay
                    raise LearningHubConflictError(
                        f"release {existing.release_id} is {existing.state.value}"
                    )
                active = self.repository.list_release_sagas(
                    model_name,
                    include_terminal=False,
                )
                if active:
                    raise LearningHubReleaseConflict(
                        f"model {model_name} already has active release "
                        f"{active[0].release_id}"
                    )
                saga = self._build_release_saga(
                    command=command,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    release_revision=release_revision,
                    model_version=model_version,
                    model_card=model_card,
                    validation_run=validation_run,
                )
                self.repository.save_release_saga(saga)
        except LearningHubReleaseConflict as exc:
            replay = self._resolve_idempotent_replay(
                model_name=model_name,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if isinstance(replay, ModelReleaseDecision):
                return replay
            raise LearningHubConflictError(str(exc)) from exc
        return self._execute_release_saga(saga)

    def _build_release_saga(
        self,
        *,
        command: dict[str, Any],
        idempotency_key: str,
        request_fingerprint: str,
        release_revision: int,
        model_version: ModelVersion,
        model_card: ModelCard,
        validation_run: ValidationRun,
    ) -> ModelReleaseSaga:
        model_name = model_version.model_name
        version = model_version.version
        release_type = ReleaseType(command["release_type"])
        rollback_target = command.get("rollback_target")
        current_production = self.repository.get_alias(model_name, ModelAlias.PRODUCTION)
        from_version = current_production.version if current_production else None
        if release_type in {ReleaseType.SHADOW, ReleaseType.CANARY} and version == from_version:
            raise LearningHubError(
                f"{release_type.value} release requires a version other than current production"
            )
        if release_type is ReleaseType.ROLLBACK:
            if current_production is None:
                raise LearningHubError("rollback requires a current production model")
            if version != current_production.version:
                raise LearningHubError(
                    "rollback command version must equal current production: "
                    f"command={version}, production={current_production.version}"
                )
            rollback_version = self.repository.get_alias(
                model_name, ModelAlias.PREVIOUS_PRODUCTION
            )
            if (
                rollback_version is None
                or rollback_version.version == version
                or (rollback_target and rollback_target != rollback_version.version)
            ):
                raise LearningHubError(
                    "rollback requires the approved previous production version"
                )
            if rollback_version.stage is ModelStage.BLOCKED:
                raise LearningHubError("rollback target is blocked")
            rollback_target = rollback_version.version
            rollback_card = self._require_model_card(model_name, rollback_target)
            if not rollback_card.is_complete:
                raise LearningHubError("rollback target requires complete model card")
            if not rollback_card.is_approved:
                raise LearningHubError("rollback target requires approved model card")
            rollback_validation = self._require_validation_run(rollback_card.validation_run_id)
            if not rollback_validation.passed:
                raise LearningHubError("rollback target requires passed validation")
            self._assert_validation_binding(
                model_version=rollback_version,
                model_card=rollback_card,
                validation_run=rollback_validation,
            )
            self._assert_backtest_gate(
                model_version=rollback_version,
                model_card=rollback_card,
                validation_run=rollback_validation,
                release_type=release_type,
            )
            self._assert_model_release_enabled(
                model_name=model_name,
                version=version,
                release_type=release_type,
                current_production_version=version,
                rollback_target=rollback_target,
                check_live_aliases=True,
                check_remote_aliases=True,
            )
        else:
            rollback_version = None

        if release_type is ReleaseType.FULL:
            staged_versions = tuple(
                candidate
                for candidate in self.repository.list_model_versions(model_name)
                if candidate.version == version
                or candidate.stage is ModelStage.PRODUCTION
                or (
                    current_production is not None
                    and candidate.version == current_production.version
                )
            )
            affected_aliases = (
                (
                    ModelAlias.PREVIOUS_PRODUCTION,
                    ModelAlias.PRODUCTION,
                    ModelAlias.CHAMPION,
                )
                if current_production and current_production.version != version
                else (ModelAlias.PRODUCTION, ModelAlias.CHAMPION)
            )
        elif release_type is ReleaseType.ROLLBACK:
            staged_versions = tuple(
                {
                    candidate.version: candidate
                    for candidate in (
                        *self.repository.list_model_versions(model_name),
                        rollback_version,
                    )
                    if candidate is not None
                    and (
                        candidate.stage is ModelStage.PRODUCTION
                        or candidate.version in {version, rollback_target}
                    )
                }.values()
            )
            affected_aliases = (
                ModelAlias.PRODUCTION,
                ModelAlias.CHAMPION,
                ModelAlias.PREVIOUS_PRODUCTION,
            )
        else:
            staged_versions = (model_version,)
            affected_aliases = (
                ModelAlias.SHADOW
                if release_type is ReleaseType.SHADOW
                else ModelAlias.CANARY,
            )

        version_snapshots = tuple(
            {
                snapshot.version: snapshot
                for snapshot in staged_versions
                if snapshot is not None
            }.values()
        )
        alias_snapshots = {
            alias: (
                current.version
                if (current := self.repository.get_alias(model_name, alias)) is not None
                else None
            )
            for alias in affected_aliases
        }
        release_id = f"model-release-{uuid4()}"
        audit_event = AuditEvent(
            event_type="learninghub.model_release.v1",
            actor=str(command["requested_by"]),
            action="rollback" if release_type is ReleaseType.ROLLBACK else "release",
            resource=f"model/{model_name}:{version}",
            outcome="approved",
            correlation_id=str(command["correlation_id"]),
            metadata={
                "release_id": release_id,
                "release_revision": release_revision,
                "release_type": release_type.value,
                "approval_id": command["approval_id"],
                "rollback_target": rollback_target,
                "affected_modules": list(command["affected_modules"]),
                "metrics": dict(validation_run.metrics),
                "scope": "global",
            },
        )
        decision_model = rollback_version if rollback_version is not None else model_version
        backtest_receipt = self.repository.get_backtest_receipt(model_name, decision_model.version)
        decision = ModelReleaseDecision(
            release_id=release_id,
            model_name=model_name,
            from_version=from_version,
            to_version=decision_model.version,
            release_type=release_type,
            reason=str(command["reason"]),
            approval_id=str(command["approval_id"]),
            rollback_target=rollback_target,
            monitoring_window=str(command["monitoring_window"]),
            success_criteria=tuple(command["success_criteria"]),
            fail_criteria=tuple(command["fail_criteria"]),
            affected_modules=tuple(command["affected_modules"]),
            requested_by=str(command["requested_by"]),
            approved_by=str(command["approved_by"]),
            audit_event_id=audit_event.event_id,
            dataset_snapshot_id=decision_model.dataset_snapshot_id,
            feature_schema_version=decision_model.feature_schema_version,
            label_version=decision_model.label_version,
            model_card_checksum=_model_card_checksum(
                self._require_model_card(model_name, decision_model.version)
            ),
            model_artifact_uri=decision_model.artifact_uri,
            release_revision=release_revision,
            idempotency_key=idempotency_key,
            scope="global",
            backtest_receipt_id=backtest_receipt.receipt_id if backtest_receipt is not None else None,
        )
        command = {
            **command,
            "rollback_target": rollback_target,
            "audit_event": audit_event,
            "decision": decision,
        }
        return ModelReleaseSaga(
            release_id=release_id,
            model_name=model_name,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            release_revision=release_revision,
            operation="MODEL_RELEASE",
            command=command,
            version_snapshots=version_snapshots,
            alias_snapshots=tuple(alias_snapshots.items()),
            decision=decision,
            lease_owner=self.worker_id,
            lease_expires_at=self._lease_expiry(),
            fence_token=1,
        )

    def _execute_release_saga(
        self,
        saga: ModelReleaseSaga,
    ) -> ModelReleaseDecision:
        # Not release_guard: the intent already reserved its revision. This
        # holds no transaction, so each checkpoint below commits on its own and
        # survives a process exit; effects run in _release_effects steps.
        with self.repository.release_execution_guard(saga.model_name):
            return self._execute_guarded_release_saga(saga)

    @contextmanager
    def _release_effects(
        self, saga: ModelReleaseSaga, *, aliases_applied: bool = False
    ) -> Iterator[None]:
        """Run one step of release effects under the durable model writer key.

        The key is released between steps, so another process may have fenced
        this saga or registered newer evidence. Check the fence here; callers
        check the evidence. Save the step's checkpoint after leaving the step,
        never inside it, or it would not be durable when the save returns.
        """
        with self.repository.release_recovery_guard(saga.model_name):
            assert_release_saga_fence(
                self.repository.get_release_saga(saga.release_id), saga
            )
            # Recheck the model contract at each effect boundary, not just at
            # admission: an intent reserved before a disable must not publish.
            # Snapshot compensation and committed alias repair are separate
            # paths and must remain available for historical releases.
            release_type = ReleaseType(saga.command["release_type"])
            self._assert_model_release_enabled(
                model_name=saga.model_name,
                version=str(saga.command["version"]),
                release_type=release_type,
                current_production_version=(
                    str(saga.command["version"])
                    if release_type is ReleaseType.ROLLBACK
                    else None
                ),
                rollback_target=(
                    str(saga.command["rollback_target"])
                    if saga.command.get("rollback_target") is not None
                    else None
                ),
                check_live_aliases=not aliases_applied,
            )
            yield

    def _execute_guarded_release_saga(
        self,
        saga: ModelReleaseSaga,
    ) -> ModelReleaseDecision:
        command = saga.command
        release_type = ReleaseType(command["release_type"])
        model_name = saga.model_name
        version = str(command["version"])
        rollback_target = command.get("rollback_target")
        approved_by = str(command["approved_by"])
        target_stage = _stage_for_release_type(release_type)
        self._require_production_release_flag(release_type)
        released_version = (
            str(rollback_target)
            if release_type is ReleaseType.ROLLBACK and rollback_target
            else version
        )
        released_alias = {
            ReleaseType.SHADOW: ModelAlias.SHADOW,
            ReleaseType.CANARY: ModelAlias.CANARY,
        }.get(release_type, ModelAlias.PRODUCTION)
        alias_mutations: list[tuple[ModelAlias, str | None]]
        effects_started = False
        try:
            # Claiming the attempt is itself a fenced write: a worker that was
            # taken over between reserving the revision and starting execution
            # must fail here rather than mutate MLflow.
            saga = self._save_saga(saga, attempt=saga.attempt + 1, last_error=None)
            with self._release_effects(saga):
                model_version = self._require_model_version(model_name, version)
                rollback_version = (
                    self._require_model_version(model_name, released_version)
                    if release_type is ReleaseType.ROLLBACK and rollback_target
                    else None
                )
                governance = self._release_governance_metadata(
                    model_name=model_name,
                    version=released_version,
                    saga=saga,
                    command=command,
                )
                effects_started = True
                strict_disabled_rollback = (
                    release_type is ReleaseType.ROLLBACK
                    and self._disabled_model_spec(model_name) is not None
                )
                expected_targets: dict[str, ModelVersion] | None = (
                    {
                        existing.version: existing
                        for existing in self.repository.list_model_versions(model_name)
                    }
                    if strict_disabled_rollback
                    else None
                )
                governed_target: ModelVersion | None = None
                if release_type is ReleaseType.FULL:
                    alias_mutations = []
                    current_production = self.repository.get_alias(
                        model_name,
                        ModelAlias.PRODUCTION,
                    )
                    for existing in self.repository.list_model_versions(model_name):
                        if (
                            existing.version != version
                            and existing.stage is ModelStage.PRODUCTION
                            and (
                                current_production is None
                                or existing.version != current_production.version
                            )
                        ):
                            self.registry.transition_stage(
                                model_name=model_name,
                                version=existing.version,
                                stage=ModelStage.RETIRED,
                            )
                            self.repository.save_model_version(
                                existing.with_stage(ModelStage.RETIRED)
                            )
                    if current_production and current_production.version != version:
                        self.registry.transition_stage(
                            model_name=model_name,
                            version=current_production.version,
                            stage=ModelStage.RETIRED,
                        )
                        self.repository.save_model_version(
                            current_production.with_stage(ModelStage.RETIRED)
                        )
                        alias_mutations.append(
                            (ModelAlias.PREVIOUS_PRODUCTION, current_production.version)
                        )
                    approved_version = (
                        model_version.with_stage(target_stage)
                        ._replace(
                            rollback_target=rollback_target,
                            monitoring_config={
                                **dict(model_version.monitoring_config),
                                **governance,
                            },
                        )
                        .with_approval(approved_by)
                    )
                    self.registry.sync_release_metadata(approved_version)
                    self.registry.transition_stage(
                        model_name=model_name,
                        version=version,
                        stage=target_stage,
                    )
                    self.repository.save_model_version(approved_version)
                    alias_mutations.extend(
                        (
                            (ModelAlias.PRODUCTION, version),
                            (ModelAlias.CHAMPION, version),
                        )
                    )
                elif release_type is ReleaseType.ROLLBACK:
                    if rollback_version is None:
                        raise LearningHubError("rollback target resolution failed")
                    for existing in self.repository.list_model_versions(model_name):
                        if existing.stage is not ModelStage.PRODUCTION:
                            continue
                        replacement_stage = (
                            ModelStage.ROLLED_BACK
                            if existing.version == model_version.version
                            else ModelStage.RETIRED
                        )
                        self.registry.transition_stage(
                            model_name=model_name,
                            version=existing.version,
                            stage=replacement_stage,
                            expected_target=(
                                existing if strict_disabled_rollback else None
                            ),
                        )
                        self.repository.save_model_version(
                            existing.with_stage(replacement_stage)
                        )
                    approved_rollback = (
                        rollback_version.with_stage(ModelStage.PRODUCTION)
                        ._replace(
                            monitoring_config={
                                **dict(rollback_version.monitoring_config),
                                **governance,
                            }
                        )
                        .with_approval(approved_by)
                    )
                    if expected_targets is not None:
                        expected_targets[rollback_version.version] = approved_rollback
                    self.registry.sync_release_metadata(
                        approved_rollback,
                        expected_target=(
                            approved_rollback if strict_disabled_rollback else None
                        ),
                    )
                    self.registry.transition_stage(
                        model_name=model_name,
                        version=rollback_version.version,
                        stage=ModelStage.PRODUCTION,
                        expected_target=(
                            approved_rollback if strict_disabled_rollback else None
                        ),
                    )
                    self.repository.save_model_version(approved_rollback)
                    alias_mutations = [
                        (ModelAlias.PRODUCTION, rollback_version.version),
                        (ModelAlias.CHAMPION, rollback_version.version),
                        (ModelAlias.PREVIOUS_PRODUCTION, model_version.version),
                    ]
                    if strict_disabled_rollback:
                        governed_target = approved_rollback
                else:
                    staged_version = model_version.with_stage(target_stage)._replace(
                        monitoring_config={
                            **dict(model_version.monitoring_config),
                            **governance,
                        }
                    )
                    self.registry.sync_release_metadata(staged_version)
                    self.registry.transition_stage(
                        model_name=model_name,
                        version=version,
                        stage=target_stage,
                    )
                    self.repository.save_model_version(staged_version)
                    alias_mutations = [(released_alias, version)]
            saga = self._save_saga(saga, state=ReleaseSagaState.MODEL_STATE_APPLIED)
            with self._release_effects(saga):
                # Re-read governance for every release type: the card, named approval,
                # validation run, or backtest receipt may have changed since model state.
                latest_governance = self._release_governance_metadata(
                    model_name=model_name,
                    version=released_version,
                    saga=saga,
                    command=command,
                )
                if latest_governance != governance:
                    raise LearningHubError(
                        f"release governance for {model_name}:{released_version} changed "
                        "after model state was staged"
                    )
                strict_disabled_rollback = (
                    release_type is ReleaseType.ROLLBACK
                    and self._disabled_model_spec(model_name) is not None
                )
                self._synchronize_aliases(
                    model_name,
                    alias_mutations,
                    expected_targets=(
                        expected_targets if strict_disabled_rollback else None
                    ),
                )
                self.registry.assert_release_governance(
                    model_name=model_name,
                    version=released_version,
                    expected=latest_governance,
                    alias=released_alias,
                    expected_target=(
                        governed_target if strict_disabled_rollback else None
                    ),
                )
            saga = self._save_saga(saga, state=ReleaseSagaState.ALIASES_APPLIED)
            audit_event = command["audit_event"]
            with self._release_effects(saga, aliases_applied=True):
                pass
            # Record audit outside release_recovery_guard so DurableAuditLog
            # commits its SQL row alongside WORM before returning (crash safety).
            self.audit_log.record(audit_event)
            saga = self._save_saga(
                saga,
                state=ReleaseSagaState.AUDIT_RECORDED,
                audit_event_id=audit_event.event_id,
            )
            decision = command["decision"]
            with self._release_effects(saga, aliases_applied=True):
                recorded = self.repository.get_release_decision(decision.release_id)
                if recorded is not None and (
                    not isinstance(recorded, ModelReleaseDecision)
                    or replace(recorded, executed_at=None) != decision
                ):
                    raise LearningHubConflictError(
                        "release receipt differs from the executed command"
                    )
                anchor = getattr(recorded, "executed_at", None) or datetime.now(UTC)
                decision = replace(decision, executed_at=anchor)
                self.repository.save_release_decision(decision)
            saga = self._save_saga(
                saga,
                state=ReleaseSagaState.RECEIPT_RECORDED,
                decision=decision,
                command={**command, "decision": decision},
            )
            self._save_saga(saga, state=ReleaseSagaState.COMPLETED)
            return decision
        except LearningHubReleaseFenced as exc:
            raise LearningHubConflictError(
                f"release {saga.release_id} was fenced by a recovery owner; "
                "the recovery owner is authoritative for compensation"
            ) from exc
        except Exception as exc:
            try:
                compensated = self._compensate_release_saga(
                    saga, failure=exc, restore_state=effects_started
                )
            except LearningHubReleaseFenced as fenced:
                raise LearningHubConflictError(
                    f"release {saga.release_id} was fenced by a recovery owner "
                    "before compensation; the recovery owner is authoritative"
                ) from fenced
            if compensated.state is ReleaseSagaState.COMPENSATION_FAILED:
                raise LearningHubError(
                    f"release {saga.release_id} failed and compensation is incomplete: "
                    + "; ".join(compensated.compensation_errors)
                ) from exc
            raise LearningHubError(
                f"release {saga.release_id} failed; durable receipt, aliases, "
                "remote stages, and model metadata were compensated"
            ) from exc

    def _lease_expiry(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.release_lease_seconds)

    def _save_saga(self, saga: ModelReleaseSaga, **changes: Any) -> ModelReleaseSaga:
        """Persist saga progress while renewing (or releasing) this lease.

        Every in-flight write renews the lease so a long release keeps recovery
        away; reaching a terminal state releases it so the saga is never left
        pinned to a worker that has finished with it.
        """

        candidate = saga.evolve(**changes)
        if candidate.terminal:
            renewed = candidate.evolve(lease_owner=None, lease_expires_at=None)
        else:
            renewed = candidate.evolve(
                lease_owner=self.worker_id,
                lease_expires_at=self._lease_expiry(),
            )
        return self.repository.save_release_saga(renewed)

    def _release_governance_metadata(
        self,
        *,
        model_name: str,
        version: str,
        saga: ModelReleaseSaga,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Validation and approval facts that must reach the runtime registry.

        These are written into the released ``ModelVersion.monitoring_config``
        and projected onto MLflow tags, so a production alias can never resolve
        to a version whose model card, validation run, actor, and approval are
        unknown to the runtime.
        """

        model_version = self._require_model_version(model_name, version)
        model_card = self._require_model_card(model_name, version)
        validation_run = self._require_validation_run(model_card.validation_run_id)
        self._assert_validation_binding(
            model_version=model_version,
            model_card=model_card,
            validation_run=validation_run,
        )
        if not validation_run.passed:
            raise LearningHubError(
                f"release target {model_name}:{version} requires a passed validation run"
            )
        if not model_card.is_complete:
            raise LearningHubError(
                f"release target {model_name}:{version} requires a complete model card"
            )
        if not model_card.is_approved:
            raise LearningHubError(
                f"release target {model_name}:{version} requires an approved model card"
            )
        release_type = ReleaseType(command["release_type"])
        decision = command["decision"]
        if release_type is ReleaseType.ROLLBACK:
            source_card = self._require_model_card(model_name, str(command["version"]))
            self._assert_release_authority(
                model_card=source_card,
                release_type=release_type,
                requested_by=str(command["requested_by"]),
                approved_by=str(command["approved_by"]),
            )
        else:
            self._assert_release_authority(
                model_card=model_card,
                release_type=release_type,
                requested_by=str(command["requested_by"]),
                approved_by=str(command["approved_by"]),
            )
        card_checksum = _model_card_checksum(model_card)
        if (
            decision.model_name != model_name
            or decision.to_version != version
            or decision.dataset_snapshot_id != model_version.dataset_snapshot_id
            or decision.feature_schema_version != model_version.feature_schema_version
            or decision.label_version != model_version.label_version
            or decision.model_artifact_uri != model_version.artifact_uri
            or decision.model_card_checksum != card_checksum
        ):
            raise LearningHubError(
                f"release target {model_name}:{version} model card or lineage changed "
                "after release intent was recorded"
            )
        metadata = {
            "release_id": saga.release_id,
            "release_revision": saga.release_revision,
            "approval_id": str(command["approval_id"]),
            "release_scope": "global",
            "requested_by": str(command["requested_by"]),
            "release_approved_by": str(command["approved_by"]),
            "model_card_checksum": card_checksum,
            "validation_run_id": model_card.validation_run_id,
            "validation_status": validation_run.status.value,
        }
        # ROLLBACK moves the production alias, and the runtime admits that alias
        # only on a PASSED receipt of the same identity, so it runs the gate
        # before any alias moves; SHADOW runs it only when evidence exists.
        backtest_receipt = self.repository.get_backtest_receipt(model_name, version)
        if release_type in {ReleaseType.FULL, ReleaseType.CANARY, ReleaseType.ROLLBACK} or (
            release_type is ReleaseType.SHADOW and backtest_receipt is not None
        ):
            backtest_receipt = self._assert_backtest_gate(
                model_version=model_version,
                model_card=model_card,
                validation_run=validation_run,
                release_type=release_type,
            )
        # Every release type, rollback included, completes only on the receipt
        # its decision recorded; the runtime refuses any other pairing.
        if decision.backtest_receipt_id != (
            backtest_receipt.receipt_id if backtest_receipt is not None else None
        ):
            raise LearningHubError(
                "backtest receipt bound to release decision was superseded or does not match target"
            )
        if backtest_receipt is not None:
            metadata["backtest_receipt_id"] = backtest_receipt.receipt_id
            metadata["backtest_status"] = backtest_receipt.status.value
            metadata["backtest_policy_version_id"] = backtest_receipt.decision_policy_version_id
            metadata["backtest_code_version"] = backtest_receipt.code_version
        return metadata

    def _synchronize_aliases(
        self,
        model_name: str,
        mutations: Sequence[tuple[ModelAlias, str | None]],
        *,
        expected_targets: Mapping[str, ModelVersion] | None = None,
    ) -> None:
        previous = {
            alias: (
                current.version
                if (current := self.repository.get_alias(model_name, alias)) is not None
                else None
            )
            for alias, _ in mutations
        }
        attempted: list[ModelAlias] = []
        try:
            for alias, version in mutations:
                attempted.append(alias)
                if version is None:
                    self.registry.clear_alias(model_name=model_name, alias=alias)
                else:
                    self.registry.set_alias(
                        model_name=model_name,
                        alias=alias,
                        version=version,
                        expected_target=(
                            expected_targets.get(version) if expected_targets else None
                        ),
                    )
        except Exception as exc:
            compensation_errors: list[str] = []
            for alias in reversed(attempted):
                try:
                    prior_version = previous[alias]
                    if prior_version is None:
                        self.registry.clear_alias(model_name=model_name, alias=alias)
                    else:
                        self.registry.set_alias(
                            model_name=model_name,
                            alias=alias,
                            version=prior_version,
                        )
                except Exception as compensation_exc:
                    compensation_errors.append(
                        f"{alias.value}={type(compensation_exc).__name__}: "
                        f"{compensation_exc}"
                    )
            if compensation_errors:
                raise LearningHubError(
                    f"release alias synchronization failed for {model_name}; "
                    "compensation incomplete and manual reconciliation is required: "
                    + "; ".join(compensation_errors)
                ) from exc
            raise LearningHubError(
                f"release alias synchronization failed for {model_name}; "
                "all attempted alias mutations were compensated"
            ) from exc

    def _restore_release_state(
        self,
        *,
        model_name: str,
        versions: Sequence[ModelVersion],
        aliases: Mapping[ModelAlias, str | None],
    ) -> list[str]:
        errors: list[str] = []

        for alias, version in reversed(tuple(aliases.items())):
            try:
                self.registry._restore_alias_versions_unsafe(
                    model_name=model_name,
                    alias=alias,
                    remote_version=version,
                    durable_version=version,
                )
            except Exception as exc:
                errors.append(f"alias:{alias.value}={type(exc).__name__}: {exc}")

        for snapshot in reversed(tuple(versions)):
            try:
                self.registry.restore_release_metadata(snapshot)
            except Exception as exc:
                errors.append(
                    f"remote-metadata:{snapshot.version}={type(exc).__name__}: {exc}"
                )
            try:
                self.registry.transition_stage(
                    model_name=model_name,
                    version=snapshot.version,
                    stage=snapshot.stage,
                )
            except Exception as exc:
                errors.append(
                    f"remote-stage:{snapshot.version}={type(exc).__name__}: {exc}"
                )
            try:
                self.repository.save_model_version(snapshot)
            except Exception as exc:
                errors.append(
                    f"durable-model:{snapshot.version}={type(exc).__name__}: {exc}"
                )

        return errors

    def _resolve_idempotent_replay(
        self,
        *,
        model_name: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> ModelReleaseDecision | ModelReleaseSaga | None:
        saga = self.repository.get_release_saga_by_idempotency(
            model_name,
            idempotency_key,
        )
        if saga is None:
            return None
        return self._assert_idempotency_fingerprint(saga, request_fingerprint)

    @staticmethod
    def _assert_idempotency_fingerprint(
        saga: ModelReleaseSaga,
        request_fingerprint: str,
    ) -> object | ModelReleaseSaga:
        if saga.request_fingerprint != request_fingerprint:
            raise LearningHubConflictError(
                f"idempotency key {saga.idempotency_key!r} was reused with "
                "a different release command"
            )
        if saga.state is ReleaseSagaState.COMPLETED:
            if saga.decision is None:
                raise LearningHubError(
                    f"completed release {saga.release_id} has no durable receipt"
                )
            return saga.decision
        return saga

    def _compensate_release_saga(
        self,
        saga: ModelReleaseSaga,
        *,
        failure: BaseException,
        restore_state: bool = True,
    ) -> ModelReleaseSaga:
        compensation_errors: list[str] = []
        saga = self._save_saga(
            saga,
            state=ReleaseSagaState.COMPENSATING,
            last_error=f"{type(failure).__name__}: {failure}",
        )
        try:
            self.repository.delete_release_decision(saga.release_id)
        except Exception as exc:
            compensation_errors.append(
                f"release-decision={type(exc).__name__}: {exc}"
            )
        if saga.operation == "ALIAS_RECONCILIATION":
            try:
                self.registry._restore_alias_versions_unsafe(
                    model_name=saga.model_name,
                    alias=ModelAlias(str(saga.command["alias"])),
                    remote_version=saga.command.get("remote_before_version"),
                    durable_version=saga.command.get("durable_before_version"),
                )
            except Exception as exc:
                compensation_errors.append(
                    f"alias-reconciliation={type(exc).__name__}: {exc}"
                )
        elif restore_state:
            compensation_errors.extend(
                self._restore_release_state(
                    model_name=saga.model_name,
                    versions=saga.version_snapshots,
                    aliases=dict(saga.alias_snapshots),
                )
            )
        outcome = "compensation_failed" if compensation_errors else "compensated"
        compensation_event = AuditEvent(
            event_type="learninghub.model_release_compensation.v1",
            actor=str(saga.command.get(
                "recovery_requested_by",
                saga.command.get("requested_by", "release-recovery"),
            )),
            action="compensate_release",
            resource=f"model/{saga.model_name}:{saga.command.get('version')}",
            outcome=outcome,
            correlation_id=str(
                saga.command.get("correlation_id", "learninghub-release-recovery")
            ),
            metadata={
                "release_id": saga.release_id,
                "release_revision": saga.release_revision,
                "failed_audit_event_id": saga.audit_event_id
                or getattr(saga.command.get("audit_event"), "event_id", None),
                "failure_type": type(failure).__name__,
                "failure": str(failure),
                "compensation_errors": list(compensation_errors),
                "scope": "global",
            },
        )
        try:
            self.audit_log.record(compensation_event)
        except Exception as exc:
            compensation_errors.append(
                f"audit-compensation={type(exc).__name__}: {exc}"
            )
        final_state = (
            ReleaseSagaState.COMPENSATION_FAILED
            if compensation_errors
            else ReleaseSagaState.COMPENSATED
        )
        return self._save_saga(
            saga,
            state=final_state,
            compensation_errors=tuple(compensation_errors),
        )

    def recover_incomplete_releases(
        self,
        *,
        model_name: str | None = None,
        release_id: str | None = None,
        requested_by: str = "release-recovery",
        take_over_live_leases: bool = False,
    ) -> tuple[ModelReleaseSaga, ...]:
        """Recover orphaned release intents after startup or operator request.

        A committed receipt is the deterministic resume point. Every earlier
        state is compensated back to the snapshots persisted before MLflow was
        touched.

        Recovery only claims a saga whose execution lease has expired (or that
        this worker already owns). A release another live worker is still
        driving keeps its lease and is skipped, so startup recovery can never
        compensate a peer mid-flight. Claiming a saga bumps its fencing token,
        which permanently locks out the previous owner's writes; a stale worker
        that wakes up later fails closed instead of resuming into compensated
        state. ``take_over_live_leases`` is an explicit operator override for a
        worker that is known to be dead before its lease expires.
        """

        if release_id is not None:
            candidate = self.repository.get_release_saga(release_id)
            sagas = [] if candidate is None else [candidate]
        else:
            sagas = self.repository.list_release_sagas(
                model_name,
                include_terminal=False,
            )
        recovered: list[ModelReleaseSaga] = []
        for candidate in sagas:
            with self.repository.release_recovery_guard(candidate.model_name):
                saga = self.repository.get_release_saga(candidate.release_id)
                if saga is None:
                    continue
                if saga.terminal:
                    recovered.append(saga)
                    continue
                if (
                    not take_over_live_leases
                    and saga.lease_active()
                    and saga.lease_owner != self.worker_id
                ):
                    self._record_recovery_skipped(saga, requested_by=requested_by)
                    continue
                saga = self._claim_release_saga(saga, requested_by=requested_by)
                durable_receipt = self.repository.get_release_decision(saga.release_id)
                if (
                    saga.state is ReleaseSagaState.RECEIPT_RECORDED
                    and durable_receipt is not None
                ):
                    completed = self._save_saga(
                        saga,
                        state=ReleaseSagaState.COMPLETED,
                        decision=durable_receipt,
                    )
                    recovered.append(completed)
                    continue
                recovered.append(
                    self._compensate_release_saga(
                        saga,
                        failure=LearningHubError(
                            f"recovered orphaned release from {saga.state.value}"
                        ),
                    )
                )
        return tuple(recovered)

    def _claim_release_saga(
        self,
        saga: ModelReleaseSaga,
        *,
        requested_by: str,
    ) -> ModelReleaseSaga:
        command = dict(saga.command)
        command["recovery_requested_by"] = requested_by
        return self._save_saga(
            saga,
            command=command,
            fence_token=saga.fence_token + 1,
        )

    def _record_recovery_skipped(
        self,
        saga: ModelReleaseSaga,
        *,
        requested_by: str,
    ) -> None:
        self.audit_log.record(
            AuditEvent(
                event_type="learninghub.model_release_recovery.v1",
                actor=requested_by,
                action="skip_recovery",
                resource=f"model/{saga.model_name}:{saga.command.get('version')}",
                outcome="lease_held_by_live_worker",
                correlation_id=str(
                    saga.command.get("correlation_id", "learninghub-release-recovery")
                ),
                metadata={
                    "release_id": saga.release_id,
                    "release_revision": saga.release_revision,
                    "state": saga.state.value,
                    "lease_owner": saga.lease_owner,
                    "lease_expires_at": (
                        saga.lease_expires_at.isoformat()
                        if saga.lease_expires_at is not None
                        else None
                    ),
                    "fence_token": saga.fence_token,
                    "scope": "global",
                },
            )
        )

    def _assert_committed_release_receipt(
        self,
        *,
        model_name: str,
        receipt: ModelReleaseDecision,
        missing_error: str = "ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED",
        conflict_error: str = "ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT",
    ) -> tuple[ModelReleaseSaga, ModelVersion]:
        """Verify that a release receipt matches its completed saga and evidence.

        Historical release identity is checked strictly against immutable
        evidence (committed receipt, saga snapshot, dataset snapshot, feature
        schema, label version, artifact URI/digest, run lineage, and MLflow
        registry target). Current approval is checked separately via the
        existing card approval rules so a valid re-approval does not break
        historical rollback or repair.
        """
        if (
            not isinstance(receipt, ModelReleaseDecision)
            or receipt.model_name != model_name
            or receipt.scope != "global"
            or type(receipt.release_revision) is not int
            or receipt.release_revision < 1
        ):
            raise LearningHubError(missing_error)
        saga = self.repository.get_release_saga(receipt.release_id)
        if (
            saga is None
            or saga.operation != "MODEL_RELEASE"
            or saga.scope != "global"
            or saga.state is not ReleaseSagaState.COMPLETED
            or saga.decision != receipt
            or saga.model_name != model_name
            or saga.release_revision != receipt.release_revision
            or saga.command.get("decision") != receipt
            or saga.idempotency_key != receipt.idempotency_key
            or saga.audit_event_id != receipt.audit_event_id
            or saga.command.get("approval_id") != receipt.approval_id
            or saga.command.get("release_type") != receipt.release_type.value
            or saga.command.get("requested_by") != receipt.requested_by
            or saga.command.get("approved_by") != receipt.approved_by
        ):
            raise LearningHubError(missing_error)
        canonical = self._require_model_version(model_name, receipt.to_version)
        card = self._require_model_card(model_name, receipt.to_version)
        validation_run = self.repository.get_validation_run(card.validation_run_id)
        snapshot = next(
            (
                row
                for row in saga.version_snapshots
                if row.model_name == model_name and row.version == receipt.to_version
            ),
            None,
        )
        # 1. Immutable historical release identity.
        if (
            not receipt.model_card_checksum
            or snapshot is None
            or canonical.dataset_snapshot_id != receipt.dataset_snapshot_id
            or canonical.feature_schema_version != receipt.feature_schema_version
            or canonical.label_version != receipt.label_version
            or canonical.artifact_uri != receipt.model_artifact_uri
            or snapshot.dataset_snapshot_id != receipt.dataset_snapshot_id
            or snapshot.feature_schema_version != receipt.feature_schema_version
            or snapshot.label_version != receipt.label_version
            or snapshot.artifact_uri != receipt.model_artifact_uri
            or (snapshot.run_id and canonical.run_id and snapshot.run_id != canonical.run_id)
            or (
                snapshot.artifact_sha256
                and self.registry._artifact_sha256(canonical) != snapshot.artifact_sha256
            )
            or card.model_name != model_name
            or card.model_version != receipt.to_version
            or card.dataset_snapshot_id != receipt.dataset_snapshot_id
            or not card.is_complete
            or validation_run is None
            or validation_run.model_name != model_name
            or validation_run.model_version != receipt.to_version
            or validation_run.dataset_snapshot_id != receipt.dataset_snapshot_id
            or not validation_run.passed
        ):
            raise LearningHubError(conflict_error)
        expected_target = canonical._replace(
            artifact_uri=receipt.model_artifact_uri,
            dataset_snapshot_id=receipt.dataset_snapshot_id,
            feature_schema_version=receipt.feature_schema_version,
            label_version=receipt.label_version,
            run_id=snapshot.run_id or canonical.run_id,
        )
        try:
            self.registry._require_model_version(
                model_name,
                receipt.to_version,
                expected=expected_target,
            )
        except (ValueError, MlflowAliasSynchronizationError) as exc:
            raise LearningHubError(conflict_error) from exc
        # 2. Current approval validity using existing governance role sets.
        allowed_roles = _GOVERNANCE_APPROVAL_ROLES | (
            {_SHADOW_AUTOMATED_APPROVAL_ROLE}
            if receipt.release_type is ReleaseType.SHADOW
            else frozenset()
        )
        if not card.is_approved or not any(
            approval.decision == "approved" and approval.role in allowed_roles
            for approval in card.approvals
        ):
            raise LearningHubError(conflict_error)
        return saga, expected_target

    def _resolve_committed_previous_production(
        self,
        *,
        model_name: str,
        current_production_version: str | None,
        missing_error: str,
        mismatch_error: str,
        conflict_error: str,
    ) -> tuple[str, ModelVersion]:
        """Derive the prior production version solely from committed FULL/ROLLBACK receipts."""
        if not current_production_version:
            raise LearningHubError(missing_error)
        receipts = [
            row
            for row in self.repository.list_release_decisions()
            if isinstance(row, ModelReleaseDecision)
            and row.model_name == model_name
            and row.release_type in {ReleaseType.FULL, ReleaseType.ROLLBACK}
        ]
        if (
            not receipts
            or any(
                type(row.release_revision) is not int or row.release_revision < 1
                for row in receipts
            )
            or len({row.release_revision for row in receipts}) != len(receipts)
        ):
            raise LearningHubError(missing_error)
        ordered = sorted(receipts, key=lambda row: row.release_revision, reverse=True)
        transition: ModelReleaseDecision | None = None
        for receipt in ordered:
            self._assert_committed_release_receipt(
                model_name=model_name,
                receipt=receipt,
                missing_error=missing_error,
                conflict_error=conflict_error,
            )
            if receipt.to_version != current_production_version:
                raise LearningHubError(mismatch_error)
            if receipt.from_version is None:
                raise LearningHubError(missing_error)
            if receipt.from_version != receipt.to_version:
                transition = receipt
                break
        if transition is None or transition.from_version is None:
            raise LearningHubError(missing_error)
        target_version = transition.from_version
        target_receipt = next(
            (
                row
                for row in ordered
                if row.release_revision < transition.release_revision
                and row.to_version == target_version
            ),
            None,
        )
        if target_receipt is None:
            raise LearningHubError(missing_error)
        _, target_expected = self._assert_committed_release_receipt(
            model_name=model_name,
            receipt=target_receipt,
            missing_error=missing_error,
            conflict_error=conflict_error,
        )
        return target_version, target_expected

    def _assert_committed_alias_repair(
        self,
        *,
        model_name: str,
        alias: ModelAlias,
        target: ModelVersion | None,
        remote_before: ModelVersion | None,
        durable_before: ModelVersion | None,
        authority: str | None = None,
    ) -> tuple[str | None, ModelVersion | None]:
        """Repair the latest already released target, never approve a new one.

        Alias drift is not a release approval. A completed release receipt and
        its actual saga establish the target; registered/validated candidates,
        remote tags or an operator's requester string do not. Compensation uses
        its separate snapshot-restore primitive and is intentionally unaffected.
        """
        target_version = target.version if target is not None else None
        is_disabled = self._disabled_model_spec(model_name) is not None
        if not is_disabled:
            if alias not in {ModelAlias.PRODUCTION, ModelAlias.CHAMPION, ModelAlias.CANARY}:
                return target_version, None
            if target is None:
                if remote_before is None and durable_before is None:
                    return None, None
                raise LearningHubError("ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED")
            kinds = (
                {ReleaseType.CANARY}
                if alias is ModelAlias.CANARY
                else {ReleaseType.FULL, ReleaseType.ROLLBACK}
            )
            receipts = [
                row
                for row in self.repository.list_release_decisions()
                if isinstance(row, ModelReleaseDecision)
                and row.model_name == model_name
                and row.release_type in kinds
            ]
            if not receipts or any(
                type(row.release_revision) is not int or row.release_revision < 1
                for row in receipts
            ):
                raise LearningHubError("ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED")
            receipt = max(receipts, key=lambda row: row.release_revision)
            if (
                sum(row.release_revision == receipt.release_revision for row in receipts) != 1
                or receipt.to_version != target_version
                or receipt.scope != "global"
            ):
                raise LearningHubError("ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED")
            saga = self.repository.get_release_saga(receipt.release_id)
            if (
                saga is None
                or saga.operation != "MODEL_RELEASE"
                or saga.scope != "global"
                or saga.state is not ReleaseSagaState.COMPLETED
                or saga.decision != receipt
                or saga.model_name != model_name
                or saga.release_revision != receipt.release_revision
                or saga.command.get("decision") != receipt
                or saga.idempotency_key != receipt.idempotency_key
                or saga.audit_event_id != receipt.audit_event_id
                or saga.command.get("approval_id") != receipt.approval_id
                or saga.command.get("release_type") != receipt.release_type.value
                or saga.command.get("requested_by") != receipt.requested_by
                or saga.command.get("approved_by") != receipt.approved_by
            ):
                raise LearningHubError("ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED")
            canonical = self._require_model_version(model_name, target_version)
            card = self._require_model_card(model_name, target_version)
            if (
                not card.is_approved
                or not receipt.model_card_checksum
                or _model_card_checksum(card) != receipt.model_card_checksum
                or canonical.dataset_snapshot_id != receipt.dataset_snapshot_id
                or canonical.artifact_uri != receipt.model_artifact_uri
            ):
                raise LearningHubError("ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT")
            expected = self._release_governance_metadata(
                model_name=model_name,
                version=target_version,
                saga=saga,
                command=saga.command,
            )
            self.registry.assert_release_governance(
                model_name=model_name,
                version=target_version,
                expected=expected,
            )
            return target_version, None

        protected = {
            ModelAlias.PRODUCTION,
            ModelAlias.CHAMPION,
            ModelAlias.CANARY,
            ModelAlias.SHADOW,
            ModelAlias.PREVIOUS_PRODUCTION,
        }
        if alias not in protected:
            return target_version, None
        if target is None:
            if remote_before is None and durable_before is None:
                return None, None
            raise LearningHubError("ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED")

        def _assert_remote_raw_lineage(expected_model: ModelVersion) -> None:
            if authority != "remote":
                return
            remote_raw = self.registry._get_remote_alias(model_name, alias)
            if remote_raw is not None:
                try:
                    self.registry._assert_target_evidence(remote_raw, expected_model)
                except ValueError as exc:
                    raise LearningHubError("ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT") from exc

        if alias is ModelAlias.PREVIOUS_PRODUCTION:
            current_production = self.repository.get_alias(
                model_name, ModelAlias.PRODUCTION
            )
            expected_previous, expected_model = self._resolve_committed_previous_production(
                model_name=model_name,
                current_production_version=(
                    current_production.version if current_production is not None else None
                ),
                missing_error="ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED",
                mismatch_error="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED",
                conflict_error="ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT",
            )
            if target_version != expected_previous:
                raise LearningHubError("ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED")
            _assert_remote_raw_lineage(expected_model)
            return target_version, expected_model
        if alias is ModelAlias.CANARY:
            kinds = {ReleaseType.CANARY}
        elif alias is ModelAlias.SHADOW:
            kinds = {ReleaseType.SHADOW}
        else:
            kinds = {ReleaseType.FULL, ReleaseType.ROLLBACK}
        receipts = [row for row in self.repository.list_release_decisions()
                    if isinstance(row, ModelReleaseDecision)
                    and row.model_name == model_name and row.release_type in kinds]
        if not receipts or any(type(row.release_revision) is not int or row.release_revision < 1
                               for row in receipts):
            raise LearningHubError("ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED")
        receipt = max(receipts, key=lambda row: row.release_revision)
        if (sum(row.release_revision == receipt.release_revision for row in receipts) != 1
                or receipt.to_version != target_version or receipt.scope != "global"):
            raise LearningHubError("ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED")
        saga, expected_model = self._assert_committed_release_receipt(
            model_name=model_name, receipt=receipt
        )
        _assert_remote_raw_lineage(expected_model)
        if alias is ModelAlias.SHADOW:
            return target_version, expected_model
        card = self._require_model_card(model_name, target_version)
        if _model_card_checksum(card) != receipt.model_card_checksum:
            raise LearningHubError("ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT")
        expected = self._release_governance_metadata(model_name=model_name,
            version=target_version, saga=saga, command=saga.command)
        self.registry.assert_release_governance(
            model_name=model_name,
            version=target_version,
            expected=expected,
            expected_target=expected_model,
        )
        return target_version, expected_model

    def reconcile_alias(
        self,
        *,
        model_name: str,
        alias: ModelAlias,
        authority: str,
        reason: str,
        requested_by: str,
        expected_release_revision: int,
        idempotency_key: str,
        release_scope: str = "global",
        tenant_id: str | None = None,
        correlation_id: str = "learninghub-alias-reconciliation",
    ) -> AliasReconciliationReceipt:
        """Governed repair path for remote/durable alias drift."""

        self._assert_global_release_scope(
            release_scope=release_scope,
            tenant_id=tenant_id,
        )
        if authority not in {"remote", "durable"}:
            raise LearningHubError(
                "alias reconciliation authority must be 'remote' or 'durable'"
            )
        if not idempotency_key.strip():
            raise LearningHubPreconditionRequiredError(
                "alias reconciliation requires idempotency_key"
            )
        command = {
            "model_name": model_name,
            "alias": alias.value,
            "authority": authority,
            "reason": reason,
            "requested_by": requested_by,
            "correlation_id": correlation_id,
            "expected_release_revision": expected_release_revision,
            "release_scope": "global",
        }
        fingerprint = _release_request_fingerprint(command)
        existing = self.repository.get_release_saga_by_idempotency(
            model_name,
            idempotency_key,
        )
        if existing is not None:
            self._assert_idempotency_fingerprint(existing, fingerprint)
            if (
                existing.state is ReleaseSagaState.COMPLETED
                and isinstance(existing.decision, AliasReconciliationReceipt)
            ):
                return existing.decision
            raise LearningHubConflictError(
                f"reconciliation {existing.release_id} is {existing.state.value}"
            )

        remote_before = self.registry.get_by_alias(model_name=model_name, alias=alias)
        durable_before = self.repository.get_alias(model_name, alias)
        target = remote_before if authority == "remote" else durable_before
        expected_target_version, expected_target = self._assert_committed_alias_repair(
            model_name=model_name,
            alias=alias,
            target=target,
            remote_before=remote_before,
            durable_before=durable_before,
            authority=authority,
        )
        command["remote_before_version"] = (
            remote_before.version if remote_before is not None else None
        )
        command["durable_before_version"] = (
            durable_before.version if durable_before is not None else None
        )
        release_id = f"alias-reconciliation-{uuid4()}"
        try:
            with self.repository.release_guard(
                model_name,
                expected_revision=expected_release_revision,
            ) as release_revision:
                if self.repository.list_release_sagas(
                    model_name,
                    include_terminal=False,
                ):
                    raise LearningHubReleaseConflict(
                        f"model {model_name} already has an active release"
                    )
                # Re-evaluate the canonical target while the original revision
                # guard owns this new intent; a different commit cannot be
                # accepted from the preflight snapshot.
                rechecked_version, rechecked_target = self._assert_committed_alias_repair(
                    model_name=model_name,
                    alias=alias,
                    target=target,
                    remote_before=remote_before,
                    durable_before=durable_before,
                    authority=authority,
                )
                if (rechecked_version, rechecked_target) != (
                    expected_target_version,
                    expected_target,
                ):
                    raise LearningHubError("ALIAS_REPAIR_TARGET_CHANGED")
                saga = ModelReleaseSaga(
                    release_id=release_id,
                    model_name=model_name,
                    idempotency_key=idempotency_key,
                    request_fingerprint=fingerprint,
                    release_revision=release_revision,
                    operation="ALIAS_RECONCILIATION",
                    command=command,
                    version_snapshots=(),
                    alias_snapshots=(
                        (
                            alias,
                            durable_before.version if durable_before is not None else None,
                        ),
                    ),
                    lease_owner=self.worker_id,
                    lease_expires_at=self._lease_expiry(),
                    fence_token=1,
                )
                self.repository.save_release_saga(saga)
        except LearningHubReleaseConflict as exc:
            existing = self.repository.get_release_saga_by_idempotency(
                model_name,
                idempotency_key,
            )
            if existing is not None:
                replay = self._assert_idempotency_fingerprint(existing, fingerprint)
                if isinstance(replay, AliasReconciliationReceipt):
                    return replay
            raise LearningHubConflictError(str(exc)) from exc

        try:
            reconcile_kwargs: dict[str, Any] = {
                "model_name": model_name,
                "alias": alias,
                "authority": authority,
                "expected_target_version": expected_target_version,
            }
            if expected_target is not None:
                reconcile_kwargs["expected_target"] = expected_target
            resolved = self.registry._reconcile_alias_unsafe(**reconcile_kwargs)
            saga = self._save_saga(saga, state=ReleaseSagaState.ALIASES_APPLIED)
            audit_event = self.audit_log.record(
                AuditEvent(
                    event_type="learninghub.alias_reconciliation.v1",
                    actor=requested_by,
                    action="reconcile_alias",
                    resource=f"model/{model_name}/alias/{alias.value}",
                    outcome="completed",
                    correlation_id=correlation_id,
                    metadata={
                        "release_id": release_id,
                        "authority": authority,
                        "reason": reason,
                        "before_remote": remote_before.version
                        if remote_before is not None
                        else None,
                        "before_durable": durable_before.version
                        if durable_before is not None
                        else None,
                        "resolved_version": resolved.version
                        if resolved is not None
                        else None,
                        "scope": "global",
                    },
                )
            )
            receipt = AliasReconciliationReceipt(
                release_id=release_id,
                model_name=model_name,
                alias=alias,
                authority=authority,
                resolved_version=resolved.version if resolved is not None else None,
                reason=reason,
                requested_by=requested_by,
                audit_event_id=audit_event.event_id,
                release_revision=saga.release_revision,
                idempotency_key=idempotency_key,
            )
            self.repository.save_release_decision(receipt)
            self._save_saga(
                saga,
                state=ReleaseSagaState.COMPLETED,
                decision=receipt,
                audit_event_id=audit_event.event_id,
            )
            return receipt
        except LearningHubReleaseFenced as exc:
            raise LearningHubConflictError(
                f"alias reconciliation {release_id} was fenced by a recovery owner"
            ) from exc
        except Exception as exc:
            compensated = self._compensate_release_saga(saga, failure=exc)
            if compensated.state is ReleaseSagaState.COMPENSATION_FAILED:
                raise LearningHubError(
                    f"alias reconciliation {release_id} failed and compensation "
                    "requires operator repair"
                ) from exc
            raise LearningHubError(
                f"alias reconciliation {release_id} failed and was compensated"
            ) from exc

    @staticmethod
    def _assert_global_release_scope(
        *,
        release_scope: str,
        tenant_id: str | None,
    ) -> None:
        if release_scope != "global" or tenant_id is not None:
            raise LearningHubError(
                "production model aliases are global; tenant-scoped release "
                "commands are not supported"
            )

    def evaluate_monitoring(
        self,
        *,
        model_name: str,
        dataset_snapshot_id: str,
        signal_type: MonitoringSignalType,
        observed_metrics: Mapping[str, float],
        baseline_metrics: Mapping[str, float],
        thresholds: Sequence[MetricThreshold] = (),
        requested_by: str = "system",
        reason: str | None = None,
        policy: DecisionPolicy | None = None,
    ) -> RetrainingRequest | None:
        snapshot = self.repository.get_dataset_snapshot(dataset_snapshot_id)
        if snapshot is None:
            raise LearningHubError(f"unknown dataset snapshot {dataset_snapshot_id}")
        production = self.repository.get_alias(model_name, ModelAlias.PRODUCTION)
        if production is None:
            production = self.repository.get_alias(model_name, ModelAlias.CHAMPION)
        if production is None:
            raise LearningHubError(f"no production model registered for {model_name}")

        effective = effective_thresholds(
            thresholds,
            policy,
            model_name=model_name,
        )

        breaches: list[MonitoringBreach] = []
        for threshold in effective:
            if threshold.metric_name not in observed_metrics:
                breaches.append(
                    MonitoringBreach(
                        metric_name=threshold.metric_name,
                        observed_value=float("nan"),
                        threshold_message=f"{threshold.metric_name} missing from monitoring input",
                        severity=ValidationStatus.FAILED.value,
                    )
                )
                continue
            baseline_value = (
                float(baseline_metrics[threshold.metric_name])
                if threshold.metric_name in baseline_metrics
                else None
            )
            status, message = threshold.evaluate(
                float(observed_metrics[threshold.metric_name]),
                baseline_value=baseline_value,
            )
            if status is ValidationStatus.PASSED:
                continue
            higher = (
                threshold.higher_is_better
                if threshold.higher_is_better is not None
                else (threshold.min_value is not None or threshold.warning_min_value is not None or threshold.max_value is None)
            )
            obs_val = float(observed_metrics[threshold.metric_name])
            deg = (
                ((baseline_value - obs_val) if higher else (obs_val - baseline_value))
                if baseline_value is not None
                else None
            )
            breaches.append(
                MonitoringBreach(
                    metric_name=threshold.metric_name,
                    observed_value=obs_val,
                    threshold_message=message or threshold.metric_name,
                    severity=status.value,
                    baseline_value=baseline_value,
                    degradation=deg,
                )
            )

        evaluation = MonitoringEvaluation(
            evaluation_id=f"monitoring-{uuid4()}",
            model_name=model_name,
            model_version=production.version,
            dataset_snapshot_id=dataset_snapshot_id,
            signal_type=signal_type,
            observed_metrics=dict(observed_metrics),
            baseline_metrics=dict(baseline_metrics),
            breaches=tuple(breaches),
            requested_by=requested_by,
            decision_policy_version_id=policy.policy_version_id if policy else None,
        )
        self.repository.save_monitoring_evaluation(evaluation)
        if not evaluation.triggered:
            return None

        request = RetrainingRequest(
            request_id=f"retrain-{uuid4()}",
            model_name=model_name,
            source_model_version=production.version,
            trigger_evaluation_id=evaluation.evaluation_id,
            trigger_type=signal_type,
            reason=reason or f"{signal_type.value.lower()} monitoring threshold breached",
            dataset_snapshot_id=dataset_snapshot_id,
            observed_metrics=dict(observed_metrics),
            baseline_metrics=dict(baseline_metrics),
            requested_by=requested_by,
            auto_promotion=False,
            decision_policy_version_id=policy.policy_version_id if policy else None,
        )
        return self.repository.save_retraining_request(request)

    def ingest_outcome_monitoring(
        self,
        *,
        model_name: str,
        dataset_snapshot_id: str,
        observed_metrics: Mapping[str, float],
        baseline_metrics: Mapping[str, float],
        thresholds: Sequence[MetricThreshold] = (),
        requested_by: str = "system",
        reason: str | None = None,
        policy: DecisionPolicy | None = None,
    ) -> RetrainingRequest | None:
        return self.evaluate_monitoring(
            model_name=model_name,
            dataset_snapshot_id=dataset_snapshot_id,
            signal_type=MonitoringSignalType.OUTCOME,
            observed_metrics=observed_metrics,
            baseline_metrics=baseline_metrics,
            thresholds=thresholds,
            requested_by=requested_by,
            reason=reason,
            policy=policy,
        )

    def monitor_prediction_drift(
        self,
        *,
        model_name: str,
        model_version: str,
        reference_rows: Sequence[Mapping[str, Any]],
        current_rows: Sequence[Mapping[str, Any]],
        reference_snapshot_id: str,
        current_snapshot_id: str,
        cohort_key: str,
        prediction_columns: Sequence[str] | None = None,
        output_types: Mapping[str, str] | None = None,
        policy: DecisionPolicy | None = None,
        decision_policy: DecisionPolicy | None = None,
        requested_by: str = "system",
        reason: str | None = None,
    ) -> MonitoringEvaluation:
        """Run the production prediction-output drift monitor.

        The model version, population cohort, output schema, and both source
        snapshots are part of the receipt. A missing policy or an incomplete
        output schema fails before Evidently runs; no built-in threshold or
        mixed-version comparison is allowed.
        """

        policy = policy or decision_policy
        if policy is None:
            raise LearningHubError(
                "prediction drift monitoring requires a resolved DecisionPolicy"
            )
        model = self.repository.get_model_version(model_name, model_version)
        if model is None:
            raise LearningHubError(f"unknown model version {model_name}:{model_version}")
        production = self.repository.get_alias(model_name, ModelAlias.PRODUCTION)
        if production is not None and production.version != model_version:
            raise LearningHubError(
                "prediction drift monitoring requires the current production model version"
            )
        configured_columns = model.monitoring_config.get("prediction_columns")
        columns = tuple(prediction_columns or configured_columns or ())
        configured_types = model.monitoring_config.get("prediction_output_types")
        types = output_types or (
            configured_types if isinstance(configured_types, Mapping) else None
        )
        if types is None:
            raise LearningHubError(
                "prediction drift monitoring requires prediction output types"
            )

        result = self.prediction_drift_monitor.run_prediction(
            reference_rows=reference_rows,
            current_rows=current_rows,
            model_name=model_name,
            model_version=model_version,
            cohort_key=cohort_key,
            prediction_columns=columns,
            output_types=types,
            reference_snapshot_id=reference_snapshot_id,
            current_snapshot_id=current_snapshot_id,
            policy=policy,
        )
        evaluation_id = f"prediction-drift-{uuid4()}"
        breaches: tuple[MonitoringBreach, ...] = ()
        if result.drift_detected:
            breaches = (
                MonitoringBreach(
                    metric_name="prediction_drift_share",
                    observed_value=result.drift_share,
                    threshold_message=(
                        "prediction output distribution drift exceeded the "
                        f"DecisionPolicy threshold (policy={policy.policy_version_id})"
                    ),
                    severity=ValidationStatus.FAILED.value,
                ),
            )
        evaluation = MonitoringEvaluation(
            evaluation_id=evaluation_id,
            model_name=model_name,
            model_version=model_version,
            # Keep generic repository consumers able to index the current
            # population while retaining the explicit pair below.
            dataset_snapshot_id=current_snapshot_id,
            signal_type=MonitoringSignalType.PREDICTION_DRIFT,
            observed_metrics={"prediction_drift_share": result.drift_share},
            baseline_metrics={},
            breaches=breaches,
            requested_by=requested_by,
            decision_policy_version_id=policy.policy_version_id,
            reference_snapshot_id=result.reference_snapshot_id,
            current_snapshot_id=result.current_snapshot_id,
            cohort_key=result.cohort_key,
            prediction_columns=result.prediction_columns,
            prediction_output_types=result.prediction_output_types or {},
            drift_detected=result.drift_detected,
            drifted_columns=result.drifted_column_names,
            drift_report_json=result.report_json,
            drift_engine=result.engine,
            alert_id=evaluation_id if result.drift_detected else None,
        )
        audit_event = self.audit_log.record(
            AuditEvent(
                event_type="learninghub.prediction_drift.v1",
                actor=requested_by,
                action="monitor_prediction_drift",
                resource=f"model/{model_name}:{model_version}",
                outcome="breached" if result.drift_detected else "healthy",
                correlation_id=evaluation_id,
                metadata=evaluation.to_dict(),
            )
        )
        evaluation = replace(evaluation, audit_event_id=audit_event.event_id)
        self.repository.save_monitoring_evaluation(evaluation)
        if result.drift_detected:
            self.repository.save_retraining_request(
                RetrainingRequest(
                    request_id=f"retrain-{uuid4()}",
                    model_name=model_name,
                    source_model_version=model_version,
                    trigger_evaluation_id=evaluation_id,
                    trigger_type=MonitoringSignalType.PREDICTION_DRIFT,
                    reason=reason or "prediction output distribution drift detected",
                    dataset_snapshot_id=current_snapshot_id,
                    observed_metrics=dict(evaluation.observed_metrics),
                    baseline_metrics={},
                    requested_by=requested_by,
                    auto_promotion=False,
                    decision_policy_version_id=policy.policy_version_id,
                )
            )
        return evaluation

    def compare_inference(
        self,
        *,
        model_name: str,
        challenger_version: str,
        inputs: Sequence[Mapping[str, Any]],
        predictor: Callable[[ModelVersion, Mapping[str, Any]], float],
        mode: InferenceComparisonMode,
        tolerance: float,
        champion_version: str | None = None,
        requested_by: str = "system",
    ) -> InferenceComparison:
        if not inputs:
            raise LearningHubError("inference comparison requires at least one input")
        champion = (
            self._require_model_version(model_name, champion_version)
            if champion_version
            else self.repository.get_alias(model_name, ModelAlias.CHAMPION)
        )
        if champion is None:
            champion = self.repository.get_alias(model_name, ModelAlias.PRODUCTION)
        if champion is None:
            raise LearningHubError(f"no champion model registered for {model_name}")
        challenger = self._require_model_version(model_name, challenger_version)

        champion_predictions: list[InferencePrediction] = []
        challenger_predictions: list[InferencePrediction] = []
        deltas: list[InferenceDelta] = []
        for index, input_row in enumerate(inputs):
            input_id = str(input_row.get("input_id") or input_row.get("entity_id") or index)
            champion_value = float(predictor(champion, input_row))
            challenger_value = float(predictor(challenger, input_row))
            champion_predictions.append(
                InferencePrediction(
                    input_id=input_id,
                    model_version=champion.version,
                    value=champion_value,
                )
            )
            challenger_predictions.append(
                InferencePrediction(
                    input_id=input_id,
                    model_version=challenger.version,
                    value=challenger_value,
                )
            )
            deltas.append(
                InferenceDelta(
                    input_id=input_id,
                    champion_value=champion_value,
                    challenger_value=challenger_value,
                )
            )

        comparison = InferenceComparison(
            comparison_id=f"inference-comparison-{uuid4()}",
            model_name=model_name,
            champion_version=champion.version,
            challenger_version=challenger.version,
            mode=mode,
            input_fingerprint=_fingerprint_inputs(inputs),
            champion_predictions=tuple(champion_predictions),
            challenger_predictions=tuple(challenger_predictions),
            deltas=tuple(deltas),
            tolerance=tolerance,
            requested_by=requested_by,
        )
        return self.repository.save_inference_comparison(comparison)

    def request_rollback_from_comparison(
        self,
        *,
        comparison_id: str,
        reason: str,
        approval_id: str,
        expected_release_revision: int,
        idempotency_key: str,
        requested_by: str = "system",
        approved_by: str = "model-review-board",
    ) -> ModelReleaseDecision:
        comparison = self.repository.get_inference_comparison(comparison_id)
        if comparison is None:
            raise LearningHubError(f"unknown inference comparison {comparison_id}")
        if not comparison.rollback_recommended:
            raise LearningHubError("comparison does not recommend rollback")
        return self.request_release(
            model_name=comparison.model_name,
            version=comparison.challenger_version,
            release_type=ReleaseType.ROLLBACK,
            reason=reason,
            approval_id=approval_id,
            rollback_target=comparison.champion_version,
            monitoring_window="immediate",
            success_criteria=("production alias points to comparison champion",),
            fail_criteria=("champion smoke prediction fails",),
            requested_by=requested_by,
            approved_by=approved_by,
            correlation_id=comparison.comparison_id,
            expected_release_revision=expected_release_revision,
            idempotency_key=idempotency_key,
        )

    def monitor_release(
        self,
        *,
        release_id: str,
        observed_metrics: Mapping[str, float],
        guardrails: Sequence[MetricThreshold],
        baseline_metrics: Mapping[str, float] | None = None,
        evaluated_by: str = "release-monitor",
        correlation_id: str = "learninghub-monitor",
    ) -> ReleaseMonitorAssessment:
        """Evaluate a live release's guardrail metrics and record an audit event.

        A breach recommends (never auto-executes) a rollback. The rollback itself
        stays an explicit, approved ``request_release(ROLLBACK)`` action.
        """

        decision = self.repository.get_release_decision(release_id)
        if decision is None:
            raise LearningHubError(f"unknown release {release_id}")

        model_name = decision.model_name
        version = decision.to_version
        monitoring_window = decision.monitoring_window
        rollback_target = decision.rollback_target

        resolved_baseline = baseline_metrics
        if resolved_baseline is None:
            model_ver = self.repository.get_model_version(model_name, version)
            if model_ver is not None and model_ver.metrics:
                resolved_baseline = model_ver.metrics

        # An incomplete observation is not a healthy release. Reject before
        # recording any assessment/audit; callers may supply an explicit real
        # policy, but missing signals must never pass by being silently skipped.
        if not guardrails:
            raise LearningHubError("release monitoring requires explicit guardrails")
        for guardrail in guardrails:
            name = guardrail.metric_name
            if not isinstance(name, str) or not name.strip():
                raise LearningHubError("release monitoring metric name must be nonblank")
            bound_names = (
                "min_value", "max_value", "warning_min_value", "warning_max_value",
                "max_degradation", "max_relative_degradation",
                "warning_max_degradation", "warning_max_relative_degradation",
            )
            bounds = {key: getattr(guardrail, key) for key in bound_names}
            if not any(value is not None for value in bounds.values()):
                raise LearningHubError(f"release monitoring comparison bound missing: {name}")
            for key, bound in bounds.items():
                if bound is None:
                    continue
                try:
                    finite_bound = isinstance(bound, (int, float)) and not isinstance(bound, bool) and isfinite(bound)
                except (TypeError, ValueError, OverflowError):
                    finite_bound = False
                if not finite_bound:
                    raise LearningHubError(f"release monitoring bound is not finite numeric: {name}.{key}")
                if "degradation" in key and bound < 0:
                    raise LearningHubError(f"release monitoring degradation bound must be nonnegative: {name}.{key}")
            if guardrail.higher_is_better is not None and not isinstance(guardrail.higher_is_better, bool):
                raise LearningHubError(f"release monitoring metric direction must be boolean: {name}")
            # Same-comparator ordering follows MetricThreshold.evaluate's hard
            # band first, warning band second; no policy values are invented.
            for lower, upper in (
                ("min_value", "max_value"), ("warning_min_value", "warning_max_value"),
                ("min_value", "warning_min_value"), ("warning_max_value", "max_value"),
                ("warning_max_degradation", "max_degradation"),
                ("warning_max_relative_degradation", "max_relative_degradation"),
            ):
                if bounds[lower] is not None and bounds[upper] is not None and bounds[lower] > bounds[upper]:
                    raise LearningHubError(f"release monitoring comparison bounds are inconsistent: {name}.{lower}/{upper}")
            if name not in observed_metrics:
                raise LearningHubError(f"release monitoring metric missing: {name}")
            value = observed_metrics[name]
            try:
                finite_observation = isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
            except (TypeError, ValueError, OverflowError):
                finite_observation = False
            if not finite_observation:
                raise LearningHubError(f"release monitoring metric is not finite: {name}")
            needs_baseline = any(bound is not None for bound in (
                guardrail.max_degradation, guardrail.max_relative_degradation,
                guardrail.warning_max_degradation, guardrail.warning_max_relative_degradation,
            ))
            if needs_baseline:
                baseline_value = resolved_baseline.get(name) if resolved_baseline is not None else None
                try:
                    finite_baseline = isinstance(baseline_value, (int, float)) and not isinstance(baseline_value, bool) and isfinite(baseline_value)
                except (TypeError, ValueError, OverflowError):
                    finite_baseline = False
                if not finite_baseline:
                    raise LearningHubError(f"release monitoring baseline missing or not finite: {name}")
                if baseline_value == 0 and (
                    guardrail.max_relative_degradation is not None
                    or guardrail.warning_max_relative_degradation is not None
                ):
                    raise LearningHubError(f"release monitoring relative baseline is zero: {name}")

        breaches = evaluate_guardrails(
            observed_metrics, guardrails, baseline_metrics=resolved_baseline
        )
        status = MonitorStatus.BREACHED if breaches else MonitorStatus.HEALTHY
        recommended_action = (
            RecommendedAction.ROLLBACK if breaches and rollback_target else RecommendedAction.NONE
        )

        audit_event = self.audit_log.record(
            AuditEvent(
                event_type="learninghub.release_monitor.v1",
                actor=evaluated_by,
                action="monitor",
                resource=f"model/{model_name}:{version}",
                outcome="breached" if breaches else "healthy",
                correlation_id=correlation_id,
                metadata={
                    "release_id": release_id,
                    "monitoring_window": monitoring_window,
                    "observed_metrics": dict(observed_metrics),
                    "breaches": [breach.to_dict() for breach in breaches],
                    "recommended_action": recommended_action.value,
                    "rollback_target": rollback_target,
                },
            )
        )

        return ReleaseMonitorAssessment(
            release_id=release_id,
            model_name=model_name,
            version=version,
            status=status,
            recommended_action=recommended_action,
            observed_metrics=dict(observed_metrics),
            breaches=breaches,
            monitoring_window=monitoring_window,
            rollback_target=rollback_target,
            evaluated_at=utcnow(),
            audit_event_id=audit_event.event_id,
        )

    @staticmethod
    def _disabled_model_spec(model_name: str):
        for spec in MODEL_SPECS.values():
            if spec.model_name == model_name and not spec.production_release_enabled:
                return spec
        return None

    def _assert_model_release_enabled(
        self,
        *,
        model_name: str,
        version: str,
        release_type: ReleaseType,
        current_production_version: str | None = None,
        rollback_target: str | None = None,
        check_live_aliases: bool = True,
        check_remote_aliases: bool = False,
    ) -> None:
        spec = self._disabled_model_spec(model_name)
        if spec is None:
            return
        blocked_message = blocked_release_message(spec)
        # ROLLBACK may restore only the committed previous production version
        # proven by completed FULL/ROLLBACK receipts; never trust an alias alone.
        if release_type is not ReleaseType.ROLLBACK:
            gaps = release_evidence_gaps(
                spec,
                self.repository,
                version=version,
                release_type=release_type.value,
                rollback_target=rollback_target,
            )
            raise LearningHubError(blocked_release_message(spec, gaps))
        if check_remote_aliases:
            for alias in (
                ModelAlias.PRODUCTION,
                ModelAlias.CHAMPION,
                ModelAlias.PREVIOUS_PRODUCTION,
            ):
                try:
                    self.registry.assert_alias_consistent(
                        model_name=model_name,
                        alias=alias,
                    )
                except MlflowAliasSynchronizationError as exc:
                    raise LearningHubError(f"{blocked_message} ({exc})") from exc
        if check_live_aliases:
            live_production = self.repository.get_alias(model_name, ModelAlias.PRODUCTION)
            if live_production is None or (
                current_production_version is not None
                and live_production.version != current_production_version
            ):
                raise LearningHubError(
                    f"{blocked_message} (rollback requires current production version)"
                )
            live_previous = self.repository.get_alias(
                model_name, ModelAlias.PREVIOUS_PRODUCTION
            )
            effective_target = (
                rollback_target
                if rollback_target is not None
                else (live_previous.version if live_previous is not None else None)
            )
            if (
                live_previous is None
                or effective_target is None
                or live_previous.version != effective_target
            ):
                raise LearningHubError(
                    f"{blocked_message} (rollback target does not match previous production alias)"
                )
            production_version = live_production.version
        else:
            production_version = current_production_version
            effective_target = rollback_target
            if not production_version or not effective_target:
                raise LearningHubError(
                    f"{blocked_message} (rollback target evidence missing)"
                )
        expected_target, _ = self._resolve_committed_previous_production(
            model_name=model_name,
            current_production_version=production_version,
            missing_error=f"{blocked_message} (committed production history missing)",
            mismatch_error=f"{blocked_message} (production history does not match current version)",
            conflict_error=f"{blocked_message} (committed production evidence conflict)",
        )
        if effective_target != expected_target:
            raise LearningHubError(
                f"{blocked_message} (rollback target does not match committed production history)"
            )

    def _assert_release_gate(
        self,
        *,
        model_version: ModelVersion,
        model_card: ModelCard,
        validation_run: ValidationRun,
        release_type: ReleaseType,
        approval_id: str,
        rollback_target: str | None,
        requested_by: str,
        approved_by: str,
    ) -> None:
        if not approval_id:
            raise LearningHubError("release requires approval_id")
        self._assert_validation_binding(
            model_version=model_version,
            model_card=model_card,
            validation_run=validation_run,
        )
        self._assert_release_authority(
            model_card=model_card,
            release_type=release_type,
            requested_by=requested_by,
            approved_by=approved_by,
        )
        if not validation_run.passed:
            raise LearningHubError("release requires passed validation")
        if not model_card.is_complete:
            raise LearningHubError("release requires complete model card")
        if not model_card.is_approved:
            raise LearningHubError("release requires approved model card")
        self._assert_model_release_enabled(
            model_name=model_version.model_name,
            version=model_version.version,
            release_type=release_type,
            current_production_version=(
                model_version.version if release_type is ReleaseType.ROLLBACK else None
            ),
            rollback_target=rollback_target,
            check_live_aliases=True,
        )
        if release_type in {ReleaseType.FULL, ReleaseType.CANARY}:
            if not rollback_target:
                raise LearningHubError("release requires rollback target")
            self._assert_backtest_gate(
                model_version=model_version,
                model_card=model_card,
                validation_run=validation_run,
                release_type=release_type,
            )
        elif release_type is ReleaseType.SHADOW:
            if (
                self.repository.get_backtest_receipt(
                    model_version.model_name,
                    model_version.version,
                )
                is not None
            ):
                self._assert_backtest_gate(
                    model_version=model_version,
                    model_card=model_card,
                    validation_run=validation_run,
                    release_type=release_type,
                )

    def _assert_backtest_gate(
        self,
        *,
        model_version: ModelVersion,
        model_card: ModelCard,
        validation_run: ValidationRun,
        release_type: ReleaseType,
    ) -> BacktestReceipt:
        """Enforce versioned backtest release gate for production release admission.

        FULL and CANARY releases fail closed if a backtest receipt is missing,
        failed, or stale with respect to model version, dataset snapshot,
        code version, or decision policy version.
        """
        receipt = self.repository.get_backtest_receipt(
            model_version.model_name,
            model_version.version,
        )
        if receipt is None:
            raise LearningHubError(
                f"release target {model_version.model_name}:{model_version.version} "
                f"requires a recorded backtest receipt for {release_type.value} release"
            )
        receipt = enforce_backtest_receipt_horizon_rules(receipt)
        if not receipt.passed:
            failed_msgs = [f.message for f in receipt.failed_rules] or [f"status={receipt.status.value}"]
            raise LearningHubError(
                f"release target {model_version.model_name}:{model_version.version} "
                f"backtest gate failed ({'; '.join(failed_msgs)})"
            )
        # The decision records only the receipt ID. Earlier code let another
        # model or version overwrite that ID, so refuse evidence that the ID
        # no longer resolves to.
        registered = self.repository.get_backtest_receipt_by_id(receipt.receipt_id)
        if registered is None or not backtest_receipts_match(receipt, registered):
            raise LearningHubError(
                f"backtest receipt {receipt.receipt_id!r} does not read back as the same "
                f"evidence for {model_version.model_name}:{model_version.version}"
            )
        if receipt.model_name != model_version.model_name:
            raise LearningHubError(
                f"backtest receipt model name {receipt.model_name!r} does not match "
                f"release model name {model_version.model_name!r}"
            )
        if receipt.model_version != model_version.version:
            raise LearningHubError(
                f"backtest receipt model version {receipt.model_version!r} does not match "
                f"release model version {model_version.version!r}"
            )
        if receipt.dataset_snapshot_id != model_version.dataset_snapshot_id:
            raise LearningHubError(
                f"stale backtest receipt: dataset snapshot {receipt.dataset_snapshot_id!r} "
                f"does not match model version dataset snapshot {model_version.dataset_snapshot_id!r}"
            )
        if model_card.dataset_snapshot_id != receipt.dataset_snapshot_id:
            raise LearningHubError(
                f"stale backtest receipt: dataset snapshot {receipt.dataset_snapshot_id!r} "
                f"does not match model card dataset snapshot {model_card.dataset_snapshot_id!r}"
            )
        if model_version.git_sha and receipt.code_version != model_version.git_sha:
            raise LearningHubError(
                f"stale backtest receipt: code version {receipt.code_version!r} "
                f"does not match model version git_sha {model_version.git_sha!r}"
            )
        if not receipt.code_version.strip():
            raise LearningHubError("backtest receipt requires non-empty code_version")
        if not receipt.decision_policy_version_id.strip():
            raise LearningHubError("backtest receipt requires non-empty decision_policy_version_id")
        if (
            validation_run.decision_policy_version_id
            and receipt.decision_policy_version_id != validation_run.decision_policy_version_id
        ):
            raise LearningHubError(
                f"stale backtest receipt: decision policy {receipt.decision_policy_version_id!r} "
                f"does not match validation run decision policy {validation_run.decision_policy_version_id!r}"
            )
        return receipt

    @staticmethod
    def _assert_release_authority(
        *,
        model_card: ModelCard,
        release_type: ReleaseType = ReleaseType.FULL,
        requested_by: str,
        approved_by: str,
    ) -> None:
        """Bind the release actors to a recorded, independent approval.

        ``requested_by`` is the authenticated caller (the API layer refuses to
        take it from the request body) and ``approved_by`` must name an approver
        already recorded on the model card in a governance role. Self-review is
        rejected for human governance roles and all Tier 2 releases
        (CANARY/FULL/ROLLBACK). SHADOW releases additionally allow the
        ``automated-validation-gate`` role, mirroring
        ``models.model_ready.contracts.require_approval_document``.
        """

        requester = str(requested_by or "").strip()
        approver = str(approved_by or "").strip()
        if not requester:
            raise LearningHubError("release requires an authenticated requested_by actor")
        if not approver:
            raise LearningHubError("release requires an approved_by actor")
        approvals = [
            approval for approval in model_card.approvals if approval.decision == "approved"
        ]
        matching = [approval for approval in approvals if approval.approver == approver]
        if release_type is ReleaseType.SHADOW:
            if not matching:
                if requester == approver:
                    raise LearningHubSelfReviewError("model release self-review is prohibited")
                raise LearningHubError(
                    f"approved_by {approver!r} does not match a recorded model card approval"
                )
            has_automated_gate = any(
                approval.role == _SHADOW_AUTOMATED_APPROVAL_ROLE for approval in matching
            )
            has_governance_role = any(
                approval.role in _GOVERNANCE_APPROVAL_ROLES for approval in matching
            )
            if not (has_automated_gate or has_governance_role):
                raise LearningHubError(
                    f"model card approval by {approver!r} is not held in a governance role "
                    + " or ".join(
                        sorted((*_GOVERNANCE_APPROVAL_ROLES, _SHADOW_AUTOMATED_APPROVAL_ROLE))
                    )
                )
            if not has_automated_gate and requester == approver:
                raise LearningHubSelfReviewError("model release self-review is prohibited")
            return
        if requester == approver:
            raise LearningHubSelfReviewError("model release self-review is prohibited")
        if not matching:
            raise LearningHubError(
                f"approved_by {approver!r} does not match a recorded model card approval"
            )
        if not any(approval.role in _GOVERNANCE_APPROVAL_ROLES for approval in matching):
            raise LearningHubError(
                f"model card approval by {approver!r} is not held in a governance role "
                + " or ".join(sorted(_GOVERNANCE_APPROVAL_ROLES))
            )

    def _require_model_version(self, model_name: str, version: str) -> ModelVersion:
        model_version = self.repository.get_model_version(model_name, version)
        if model_version is None:
            raise ModelRegistryError(f"unknown model version {model_name}:{version}")
        return model_version

    def _require_model_card(self, model_name: str, version: str) -> ModelCard:
        model_card = self.repository.get_model_card(model_name, version)
        if model_card is None:
            raise LearningHubError(f"missing model card for {model_name}:{version}")
        return model_card

    def _require_validation_run(self, validation_run_id: str) -> ValidationRun:
        validation_run = self.repository.get_validation_run(validation_run_id)
        if validation_run is None:
            raise LearningHubError(f"missing validation run {validation_run_id}")
        return validation_run

    # Feature & Label Registry APIs
    def create_feature(self, feature: FeatureDefinition) -> FeatureDefinition:
        return self.repository.save_feature(feature)

    def get_feature(
        self, feature_name: str, version: str | None = None
    ) -> FeatureDefinition | None:
        return self.repository.get_feature(feature_name, version)

    def list_features(self) -> list[FeatureDefinition]:
        return self.repository.list_features()

    def approve_feature(self, feature_name: str, approved_by: str) -> FeatureDefinition:
        feature = self.repository.get_feature(feature_name)
        if feature is None:
            raise LearningHubError(f"unknown feature {feature_name}")
        approved = FeatureDefinition(
            feature_id=feature.feature_id,
            feature_name=feature.feature_name,
            version=feature.version,
            status="ACTIVE",
            owner=feature.owner,
            domain=feature.domain,
            entity_type=feature.entity_type,
            entity_key=feature.entity_key,
            grain=feature.grain,
            value_type=feature.value_type,
            unit=feature.unit,
            semantic_type=feature.semantic_type,
            source_table=feature.source_table,
            source_view=feature.source_view,
            source_system=feature.source_system,
            calculation_sql_uri=feature.calculation_sql_uri,
            feature_available_time_rule=feature.feature_available_time_rule,
            refresh_frequency=feature.refresh_frequency,
            allowed_model_names=feature.allowed_model_names,
            forbidden_model_names=feature.forbidden_model_names,
            quality_rules=feature.quality_rules,
            null_policy=feature.null_policy,
            pii_classification=feature.pii_classification,
            lineage=feature.lineage,
            created_at=feature.created_at,
            updated_at=datetime.now(UTC),
            approved_by=approved_by,
        )
        return self.repository.save_feature(approved)

    def create_feature_set(self, feature_set: FeatureSet) -> FeatureSet:
        return self.repository.save_feature_set(feature_set)

    def get_feature_set(self, feature_set_id: str) -> FeatureSet | None:
        return self.repository.get_feature_set(feature_set_id)

    def create_label(self, label: LabelDefinition) -> LabelDefinition:
        return self.repository.save_label(label)

    def get_label(self, label_name: str, version: str | None = None) -> LabelDefinition | None:
        return self.repository.get_label(label_name, version)

    def list_labels(self) -> list[LabelDefinition]:
        return self.repository.list_labels()

    def approve_label(self, label_name: str, approved_by: str) -> LabelDefinition:
        label = self.repository.get_label(label_name)
        if label is None:
            raise LearningHubError(f"unknown label {label_name}")
        approved = LabelDefinition(
            label_id=label.label_id,
            label_name=label.label_name,
            version=label.version,
            status="ACTIVE",
            owner=label.owner,
            entity_type=label.entity_type,
            entity_key=label.entity_key,
            outcome_definition=label.outcome_definition,
            outcome_unit=label.outcome_unit,
            label_window_start_rule=label.label_window_start_rule,
            label_window_end_rule=label.label_window_end_rule,
            label_maturity_rule=label.label_maturity_rule,
            source_table=label.source_table,
            calculation_sql_uri=label.calculation_sql_uri,
            allowed_models=label.allowed_models,
            forbidden_models=label.forbidden_models,
            quality_rules=label.quality_rules,
            treatment_dependency=label.treatment_dependency,
            contamination_risk=label.contamination_risk,
            created_at=label.created_at,
            approved_by=approved_by,
        )
        return self.repository.save_label(approved)

    def create_label_set(self, label_set: LabelSet) -> LabelSet:
        return self.repository.save_label_set(label_set)

    def get_label_set(self, label_set_id: str) -> LabelSet | None:
        return self.repository.get_label_set(label_set_id)


def _stage_for_release_type(release_type: ReleaseType) -> ModelStage:
    if release_type is ReleaseType.SHADOW:
        return ModelStage.SHADOW
    if release_type is ReleaseType.CANARY:
        return ModelStage.CANARY
    if release_type is ReleaseType.FULL:
        return ModelStage.PRODUCTION
    return ModelStage.ROLLED_BACK


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()


def _model_card_checksum(model_card: ModelCard) -> str:
    return compute_content_digest(_canonical_json_bytes(model_card.to_dict()))


def _release_request_fingerprint(command: Mapping[str, Any]) -> str:
    payload = {
        key: value
        for key, value in command.items()
        if key not in {"correlation_id", "audit_event", "decision"}
    }
    return f"sha256:{sha256(_canonical_json_bytes(payload)).hexdigest()}"


def _fingerprint_inputs(inputs: Sequence[Mapping[str, Any]]) -> str:
    return f"sha256:{sha256(_canonical_json_bytes(list(inputs))).hexdigest()}"


__all__ = [
    "DEFAULT_RELEASE_LEASE_SECONDS",
    "AliasReconciliationReceipt",
    "BacktestReceipt",
    "LearningHubConflictError",
    "LearningHubError",
    "LearningHubPreconditionRequiredError",
    "LearningHubService",
    "ModelReleaseDecision",
    "ReleaseType",
    "evaluate_backtest_run",
]
