"""Production model registry and artifact evidence (ODP-PV-013).

These tests prove the Learning Hub model lifecycle runs on **durable** artifact
and model-registry storage with auditable evidence, instead of demo in-memory
registry state. The three task acceptance criteria are covered:

1. Model versions, validation metrics, aliases, shadow/canary, promotion, and
   rollback persist (verified by simulating a process restart).
2. Model cards carry data snapshot, feature set, policy/version, owner,
   approval, and a rollback link.
3. Product E2E can promote/rollback a deterministic model with audit
   traceability and tamper-evident artifact digests.

"Process restart" is simulated by closing the durable engine and rebuilding the
durable repositories against the same on-disk SQLite file.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid5

import pytest
from fastapi.testclient import TestClient
from mlflow.tracking import MlflowClient

from apps.api.oday_api.main import create_app
from models.shared_ml import (
    ArtifactKind,
    InMemoryArtifactStore,
    MetricThreshold,
    ModelAlias,
    ModelCard,
    ModelCardApproval,
    ModelRiskLevel,
    ModelStage,
    ModelVersion,
    SegmentMetric,
    ValidationRun,
    artifact_uri,
    build_model_registry_evidence,
    compute_content_digest,
)
from models.shared_ml.model_ready_receipt import (
    PRODUCTION_CAPABILITIES,
    RECEIPT_SCHEMA_VERSION,
    ROW_SCOPE,
    load_model_ready_receipt,
    receipt_release_refusal,
)
from modules.avm.infrastructure import LifelinesLiquiditySurvivalAdapter
from modules.learninghub import (
    LearningHubService,
    MlflowRegistryAdapter,
    ReleaseType,
    run_learninghub_release,
)
from modules.learninghub.application.release import (
    LearningHubError,
    ModelReleaseDecision,
    _model_card_checksum,
)
from modules.learninghub.domain.dataset_snapshot import (
    DatasetSnapshotError,
    PointInTimeViolation,
)
from modules.learninghub.infrastructure.mlflow_adapter import (
    MlflowAliasSynchronizationError,
    release_governance_values,
)
from product_ops.modeling.contracts import MODEL_SPECS, DataBounds
from product_ops.modeling.install_views import (
    ELIGIBILITY_PREREQUISITE_SQL,
    ModelReadyViewInstaller,
)
from product_ops.modeling.model_ready_receipt import build_receipt
from product_ops.modeling.release import (
    BoundedModelTrainingRelease,
    prepare_model_rows,
)
from product_ops.modeling.release import (
    main as release_main,
)
from product_ops.modeling.storage import ModelReadyDataError, PostgresModelReadySource
from shared.auth import Role
from shared.governance import default_model_performance_drift_policy
from shared.infrastructure.persistence import (
    DurableArtifactStore,
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from tests.integration._authz import auth_headers
from tests.integration._model_publish_flag_fixture import enable_model_publish
from tests.integration.test_model_ready_geo_views import (
    FUTURE_H3_INDEX,
    H3_INDEX,
    ORIGIN,
    _install_minimal_authoritative_schema,
    _PsycopgInstallationClient,
    _seed_point_in_time_history,
)
from tests.integration.test_model_ready_geo_views import inventory_source as inventory_source
from tests.integration.test_model_ready_materialization import _inventory_adapter
from tests.integration.test_model_training_release import _simulated_training_case

MODEL_NAME = "forecast_revenue_interval"
SNAPSHOT_TIME = datetime(2026, 6, 27, 8, 0, tzinfo=UTC)
PREDICTION_TIME = datetime(2026, 6, 27, 9, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    return str(tmp_path / "model_registry.sqlite3")


def _mlflow_db_path(db_path: str) -> Path:
    path = Path(db_path)
    return path.with_name(f"{path.stem}.mlflow.sqlite3")


def _mlflow_sqlite_uri(db_path: str) -> str:
    return f"sqlite:///{_mlflow_db_path(db_path)}"


def _rows() -> list[dict[str, object]]:
    return [
        {
            "view_name": "store_machine_timeseries_view",
            "view_version": "store-machine-timeseries-view-v1",
            "entity_id": "store-001",
            "feature_snapshot_time": SNAPSHOT_TIME.isoformat(),
            "prediction_origin_time": PREDICTION_TIME.isoformat(),
            "source_snapshot_ids": ["pos-20260627", "machine-20260627"],
            "data_quality_score": 0.98,
            "confidence": 0.95,
            "labels": {"w4_revenue": 410_000},
            "label_maturity_time": SNAPSHOT_TIME.isoformat(),
            "features": {"event_time": SNAPSHOT_TIME.isoformat(), "revenue_lag_7d": 92_000},
        },
        {
            "view_name": "store_machine_timeseries_view",
            "view_version": "store-machine-timeseries-view-v1",
            "entity_id": "store-002",
            "feature_snapshot_time": SNAPSHOT_TIME.isoformat(),
            "prediction_origin_time": PREDICTION_TIME.isoformat(),
            "source_snapshot_ids": ["pos-20260627"],
            "data_quality_score": 0.97,
            "confidence": 0.94,
            "labels": {"w4_revenue": 380_000},
            "label_maturity_time": SNAPSHOT_TIME.isoformat(),
            "features": {"event_time": SNAPSHOT_TIME.isoformat(), "revenue_lag_7d": 88_000},
        },
    ]


def _model_card(version: str, dataset_snapshot_id: str, validation_run_id: str) -> ModelCard:
    return ModelCard(
        model_name=MODEL_NAME,
        model_version=version,
        owner="ml-platform",
        risk_level=ModelRiskLevel.R3,
        intended_use="ForecastOps 4/8/12/24 week revenue interval input",
        not_intended_use="Direct store closure, pricing, or campaign execution",
        dataset_snapshot_id=dataset_snapshot_id,
        validation_run_id=validation_run_id,
        feature_set_id="fs_forecastops_v1",
        label_set_id="ls_forecastops_w4_v1",
        training_period="2026-01-01/2026-05-31",
        validation_period="2026-06-01/2026-06-27",
        algorithm="seasonal_baseline_plus_gradient_boosting",
        baseline="seasonal_naive_v1",
        metrics_summary={"w4_smape": 0.11, "p80_coverage": 0.82},
        segment_metrics=({"segment_name": "region", "segment_value": "north", "w4_smape": 0.10},),
        calibration_summary={"p80_coverage": 0.82},
        explainability_method="feature_importance",
        limitations=("synthetic fixture validation only",),
        known_biases=("low volume stores have wider error bands",),
        rollback_conditions=(
            "p80_coverage < 0.75 for 2 consecutive monitoring windows",
            "red_alert_precision drops below approved threshold",
        ),
        approvals=(ModelCardApproval(approver="reviewer-a", role="model-review-board"),),
    )


def _artifact_bytes(version: str) -> bytes:
    """Deterministic, version-specific 'model weights' payload."""
    return f"forecast-model-weights::{version}".encode()


def _prepare_candidate(
    service: LearningHubService,
    artifact_store: DurableArtifactStore | InMemoryArtifactStore,
    version: str,
) -> tuple[ModelVersion, object]:
    snapshot = service.register_dataset_snapshot(
        _rows(), dataset_snapshot_id=f"forecast-training-{version}"
    )
    policy = default_model_performance_drift_policy()
    validation = service.validate_candidate(
        model_name=MODEL_NAME,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
        thresholds=(
            MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
            MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
            MetricThreshold("normalized_mae", max_value=0.35),
        ),
        segment_metrics=(
            SegmentMetric(
                segment_name="region",
                segment_value="north",
                metrics={"w4_smape": 0.10},
                record_count=1,
            ),
        ),
        calibration_summary={"p80_coverage": 0.82},
        decision_policy=policy,
    )
    assert validation.passed

    service.evaluate_backtest(
        model_name=MODEL_NAME,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="abc1234",
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
        thresholds=(
            MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
            MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
            MetricThreshold("normalized_mae", max_value=0.35),
        ),
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.82},
    )

    # Store the real artifact and bind the model version to its content digest.
    record = artifact_store.put_artifact(
        model_name=MODEL_NAME,
        version=version,
        kind=ArtifactKind.MODEL,
        data=_artifact_bytes(version),
        content_type="application/octet-stream",
        metadata={"run_id": f"mlflow-run-{version}"},
    )
    model_version = ModelVersion(
        model_name=MODEL_NAME,
        version=version,
        artifact_uri=record.uri,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        feature_schema_version="store-machine-timeseries-view-v1",
        label_version="forecast-w4-revenue-v1",
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82},
        run_id=f"mlflow-run-{version}",
        git_sha="abc1234",
    )
    registered = service.register_model_version(
        model_version=model_version,
        model_card=_model_card(version, snapshot.dataset_snapshot_id, validation.validation_run_id),
        validation_run=validation,
    )
    return registered, record


def _build_durable(db_path: str) -> tuple[SqliteEngine, LearningHubService, DurableArtifactStore]:
    engine = SqliteEngine(db_path)
    store = SqliteDocumentStore(engine)
    repository = DurableLearningHubRepository(store)
    mlflow_uri = _mlflow_sqlite_uri(db_path)
    mlflow_client = MlflowClient(tracking_uri=mlflow_uri, registry_uri=mlflow_uri)
    experiment_name = "oday-plus-learninghub"
    if mlflow_client.get_experiment_by_name(experiment_name) is None:
        mlflow_client.create_experiment(
            experiment_name,
            artifact_location=(Path(db_path).parent / "mlruns").resolve().as_uri(),
        )
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(
            repository,
            tracking_uri=mlflow_uri,
            experiment_name=experiment_name,
            client=mlflow_client,
        ),
        audit_log=DurableAuditLog(engine),
    )
    return engine, service, DurableArtifactStore(store)


def _release(service: LearningHubService, **kwargs):
    kwargs.setdefault(
        "expected_release_revision",
        service.repository.get_release_revision(str(kwargs["model_name"])),
    )
    kwargs.setdefault("idempotency_key", str(kwargs["approval_id"]))
    # The approver is the identity recorded on the model card and is never the
    # requester (separation of duties, ODP-LEARNINGHUB-PROD-FIX-001).
    kwargs.setdefault("requested_by", "ml-owner")
    kwargs.setdefault("approved_by", "reviewer-a")
    return service.request_release(**kwargs)


def _historical_release(
    service: LearningHubService,
    monkeypatch: pytest.MonkeyPatch,
    *,
    model_key: str,
    **kwargs,
):
    """Create a pre-disable historical release in this isolated test only.

    This is not real-label evidence or a current release approval. For disabled
    models, the canonical MODEL_SPECS entry is restored immediately after the
    historical release completes (or raises).
    """
    spec = MODEL_SPECS[model_key]
    if spec.production_release_enabled:
        return _release(service, **kwargs)
    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        decision = _release(service, **kwargs)
    assert MODEL_SPECS[model_key].production_release_enabled is False
    return decision


def _release_side_effect_snapshot(service: LearningHubService, model_name: str) -> dict[str, object]:
    repository = service.repository
    client = service.registry._require_client()
    return {
        "versions": tuple(repository.list_model_versions(model_name)),
        "aliases": {alias: repository.get_alias(model_name, alias) for alias in ModelAlias},
        "revision": repository.get_release_revision(model_name),
        "sagas": tuple(repository.list_release_sagas(model_name)),
        "decisions": tuple(repository.list_release_decisions()),
        "audit": tuple(service.audit_log.list_events()),
        "remote_aliases": dict(client.get_registered_model(model_name).aliases),
        "remote_versions": tuple(
            sorted(
                (raw.version, raw.current_stage, dict(raw.tags), tuple(raw.aliases))
                for raw in client.search_model_versions(f"name='{model_name}'")
            )
        ),
    }


def _assert_disabled_model_rejects_new_releases(
    service: LearningHubService,
    *,
    model_key: str,
    version: str,
    rollback_target: str,
) -> None:
    """After contract restoration, new SHADOW/CANARY/FULL must fail with zero side effects."""
    spec = MODEL_SPECS[model_key]
    if spec.production_release_enabled:
        return
    assert spec.production_release_enabled is False
    if model_key == "sitescore":
        assert (
            spec.production_block_reason
            == "SITESCORE_REAL_LABEL_EVIDENCE_AND_INDEPENDENT_APPROVAL_REQUIRED"
        )
    before = _release_side_effect_snapshot(service, spec.model_name)
    for release_type in (ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL):
        with pytest.raises(
            LearningHubError,
            match=f"{spec.key} production release is BLOCKED: {spec.production_block_reason}",
        ):
            _release(
                service,
                model_name=spec.model_name,
                version=version,
                release_type=release_type,
                reason=f"blocked {release_type.value} after restore",
                approval_id=f"approval-{model_key}-blocked-{release_type.value}",
                rollback_target=(
                    rollback_target
                    if release_type in {ReleaseType.CANARY, ReleaseType.FULL}
                    else None
                ),
                monitoring_window="24h",
                success_criteria=("mae within threshold",),
                fail_criteria=("mae regresses",),
                correlation_id=f"corr-{model_key}-blocked-{release_type.value}",
            )
        assert _release_side_effect_snapshot(service, spec.model_name) == before


# -- 1. lifecycle persistence across restart ----------------------------------


def test_full_lifecycle_promote_rollback_survives_restart(db_path) -> None:
    engine, service, artifacts = _build_durable(db_path)
    enable_model_publish(service, tenant_id='tenant-modeling')
    try:
        v1, _ = _prepare_candidate(service, artifacts, "1.0.0")
        v2, _ = _prepare_candidate(service, artifacts, "1.1.0")

        # shadow -> full promote v1 -> full promote v2 (retires v1)
        _release(
            service,
            model_name=MODEL_NAME,
            version=v1.version,
            release_type=ReleaseType.SHADOW,
            reason="shadow before promotion",
            approval_id="approval-shadow-001",
            rollback_target=None,
            monitoring_window="24h",
            success_criteria=("schema valid",),
            fail_criteria=("missing model card",),
            requested_by="ml-owner",
            correlation_id="corr-shadow",
        )
        _release(
            service,
            model_name=MODEL_NAME,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote validated champion",
            approval_id="approval-full-001",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("smoke prediction passed",),
            fail_criteria=("p80 coverage below threshold",),
            requested_by="ml-owner",
            correlation_id="corr-full-1",
        )
        _release(
            service,
            model_name=MODEL_NAME,
            version=v2.version,
            release_type=ReleaseType.FULL,
            reason="better error and coverage",
            approval_id="approval-full-002",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("smoke prediction passed",),
            fail_criteria=("coverage regression",),
            requested_by="ml-owner",
            correlation_id="corr-full-2",
        )
    finally:
        engine.close()

    # --- simulated restart ---
    engine2, service2, artifacts2 = _build_durable(db_path)
    try:
        repo = service2.repository
        # Promotion state persisted.
        assert repo.get_alias(MODEL_NAME, ModelAlias.PRODUCTION).version == "1.1.0"
        assert repo.get_alias(MODEL_NAME, ModelAlias.CHAMPION).version == "1.1.0"
        assert repo.get_alias(MODEL_NAME, ModelAlias.PREVIOUS_PRODUCTION).version == "1.0.0"
        assert repo.get_alias(MODEL_NAME, ModelAlias.SHADOW).version == "1.0.0"
        assert repo.get_model_version(MODEL_NAME, "1.1.0").stage is ModelStage.PRODUCTION
        assert repo.get_model_version(MODEL_NAME, "1.0.0").stage is ModelStage.RETIRED
        assert {mv.version for mv in repo.list_model_versions(MODEL_NAME)} == {"1.0.0", "1.1.0"}

        # Metrics + validation persisted.
        v2 = repo.get_model_version(MODEL_NAME, "1.1.0")
        assert v2.metrics["p80_coverage"] == 0.82
        card = repo.get_model_card(MODEL_NAME, "1.1.0")
        assert repo.get_validation_run(card.validation_run_id).passed

        # Artifacts survived restart and remain tamper-evident.
        assert artifacts2.verify("forecast_revenue_interval/1.1.0/model")
        assert artifacts2.open_artifact("forecast_revenue_interval/1.1.0/model") == _artifact_bytes(
            "1.1.0"
        )

        # Rollback after restart via the worker entrypoint.
        rollback = run_learninghub_release(
            {
                "model_name": MODEL_NAME,
                "version": "1.1.0",
                "release_type": "ROLLBACK",
                "reason": "coverage watch window breached",
                "approval_id": "approval-rollback-001",
                "rollback_target": "1.0.0",
                "monitoring_window": "immediate",
                "success_criteria": ["alias points at previous model"],
                "fail_criteria": ["smoke prediction fails"],
                "requested_by": "on-call",
                "approved_by": "reviewer-a",
                "correlation_id": "corr-rollback",
                "expected_release_revision": repo.get_release_revision(MODEL_NAME),
                "idempotency_key": "approval-rollback-001",
            },
            service=service2,
        )
        assert rollback.from_version == "1.1.0"
        assert rollback.to_version == "1.0.0"
        assert repo.get_alias(MODEL_NAME, ModelAlias.PRODUCTION).version == "1.0.0"
        assert repo.get_model_version(MODEL_NAME, "1.1.0").stage is ModelStage.ROLLED_BACK
    finally:
        engine2.close()

    # --- second restart: rollback decision + audit trail persisted ---
    engine3, service3, _ = _build_durable(db_path)
    try:
        repo = service3.repository
        assert repo.get_alias(MODEL_NAME, ModelAlias.PRODUCTION).version == "1.0.0"
        decisions = repo.list_release_decisions()
        kinds = [d.release_type.value for d in decisions]
        assert kinds.count("ROLLBACK") == 1
        assert {"SHADOW", "FULL", "ROLLBACK"} <= set(kinds)

        # Audit traceability: every release/rollback recorded an audit event,
        # correlation-indexed and retrievable after restart.
        events = service3.audit_log.list_events()
        assert any(e.action == "rollback" for e in events)
        assert len(service3.audit_log.list_events(correlation_id="corr-rollback")) == 1
        for decision in decisions:
            assert decision.audit_event_id is not None
    finally:
        engine3.close()


# -- 2. model card completeness + links ---------------------------------------


def test_model_card_carries_required_links(db_path) -> None:
    engine, service, artifacts = _build_durable(db_path)
    try:
        _prepare_candidate(service, artifacts, "1.0.0")
        card = service.repository.get_model_card(MODEL_NAME, "1.0.0")
    finally:
        engine.close()

    assert card.is_complete
    assert card.is_approved
    assert card.owner == "ml-platform"
    assert card.dataset_snapshot_id == "forecast-training-1.0.0"
    assert card.feature_set_id == "fs_forecastops_v1"
    assert card.label_set_id == "ls_forecastops_w4_v1"
    assert card.validation_run_id  # links to the validation run
    assert card.rollback_conditions  # rollback link/policy present
    assert card.approvals[0].role == "model-review-board"


# -- 3. content-addressed artifact evidence -----------------------------------


def test_artifact_content_addressing_and_tamper_evidence(db_path) -> None:
    engine = SqliteEngine(db_path)
    store = DurableArtifactStore(SqliteDocumentStore(engine))
    try:
        data = _artifact_bytes("1.0.0")
        record = store.put_artifact(
            model_name=MODEL_NAME, version="1.0.0", kind=ArtifactKind.MODEL, data=data
        )
        # URI is derived from the content digest -> binds bytes to the version.
        assert record.content_digest == compute_content_digest(data)
        assert record.uri == artifact_uri(record.content_digest)
        assert record.size_bytes == len(data)
        assert store.verify(record.artifact_id)

        # Re-putting identical bytes is idempotent (same digest + uri).
        again = store.put_artifact(
            model_name=MODEL_NAME, version="1.0.0", kind=ArtifactKind.MODEL, data=data
        )
        assert again.content_digest == record.content_digest

        # Different bytes -> different digest (no silent collision).
        other = store.put_artifact(
            model_name=MODEL_NAME,
            version="1.1.0",
            kind=ArtifactKind.MODEL,
            data=_artifact_bytes("1.1.0"),
        )
        assert other.content_digest != record.content_digest

        # Unknown artifact fails verification rather than erroring.
        assert not store.verify("forecast_revenue_interval/9.9.9/model")
        assert len(store.list_artifacts(MODEL_NAME)) == 2
        assert len(store.list_artifacts_for_version(MODEL_NAME, "1.0.0")) == 1
    finally:
        engine.close()

    # Digest is stable across a restart (content-addressed, not session-bound).
    reopened = SqliteEngine(db_path)
    try:
        store2 = DurableArtifactStore(SqliteDocumentStore(reopened))
        assert store2.verify("forecast_revenue_interval/1.0.0/model")
    finally:
        reopened.close()


# -- evidence manifest --------------------------------------------------------


def test_registry_evidence_manifest_is_audit_complete(db_path) -> None:
    engine, service, artifacts = _build_durable(db_path)
    enable_model_publish(service, tenant_id='tenant-modeling')
    try:
        v1, _ = _prepare_candidate(service, artifacts, "1.0.0")
        _release(
            service,
            model_name=MODEL_NAME,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote",
            approval_id="approval-full-001",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("ok",),
            fail_criteria=("regress",),
            correlation_id="corr-evidence",
        )
        evidence = build_model_registry_evidence(
            model_name=MODEL_NAME,
            repository=service.repository,
            artifact_store=artifacts,
        )
    finally:
        engine.close()

    payload = evidence.to_dict()
    # JSON-serializable audit artifact.
    assert json.loads(json.dumps(payload))

    assert payload["model_name"] == MODEL_NAME
    assert payload["aliases"]["production"] == "1.0.0"
    assert payload["aliases"]["champion"] == "1.0.0"
    assert len(payload["release_decisions"]) == 1

    entry = payload["versions"][0]
    assert entry["version"] == "1.0.0"
    assert entry["stage"] == "production"
    assert entry["validation_status"] == "PASSED"
    assert entry["artifact_uri"].startswith("odp-artifact://sha256/")
    assert entry["model_card"]["is_complete"] is True
    assert entry["model_card"]["is_approved"] is True
    assert entry["model_card"]["rollback_conditions"]
    # The version's artifact digest is embedded in the manifest.
    assert entry["artifacts"][0]["content_digest"] == compute_content_digest(
        _artifact_bytes("1.0.0")
    )


def _data_origin_application(
    service: LearningHubService, artifact_store: DurableArtifactStore, loaded
) -> BoundedModelTrainingRelease:
    return BoundedModelTrainingRelease(
        source=SimpleNamespace(load=lambda _spec, _bounds: loaded),
        service=service,
        artifact_store=artifact_store,
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy(),
    )


def _assert_recorded_data_origin(db_path: str, model_name: str, label: str) -> None:
    """Reopen both stores, so nothing asserted here comes from the training process."""
    engine, service, _ = _build_durable(db_path)
    try:
        remote, = service.registry._require_client().search_model_versions(
            f"name = '{model_name}'"
        )
        durable = service.repository.get_model_version(model_name, "1.0.0")
        card = service.repository.get_model_card(model_name, "1.0.0")
    finally:
        engine.close()
    tagged = json.loads(remote.tags["oday.model_version.monitoring_config"])
    assert tagged["data_origin"] == label
    assert dict(durable.monitoring_config) == tagged
    simulated = label == "SIMULATED"
    assert any("SIMULATED" in text for text in card.limitations) is simulated
    assert ("SIMULATED" in json.dumps(dict(remote.tags))) is simulated


@pytest.mark.parametrize(
    "origins", [("simulated", "real"), ("real", "simulated")], ids=["to-real", "to-simulated"]
)
@pytest.mark.parametrize("model_key", ["forecastops", "avm-liquidity"])
def test_data_origin_label_reads_back_from_mlflow_and_follows_a_retrain(
    db_path, monkeypatch: pytest.MonkeyPatch, model_key: str, origins: tuple[str, str]
) -> None:
    """MLflow tags are upserted, so a retrain must overwrite the earlier label."""
    # The registry accepts a retrain only with the same artifact. A survival
    # artifact embeds its fit time, so the refit reuses the first one's bytes.
    serialize = LifelinesLiquiditySurvivalAdapter.serialize_artifact
    serialized: list[str] = []

    def first_artifact(adapter: LifelinesLiquiditySurvivalAdapter) -> str:
        if not serialized:
            serialized.append(serialize(adapter))
        return serialized[0]

    monkeypatch.setattr(LifelinesLiquiditySurvivalAdapter, "serialize_artifact", first_artifact)
    spec, loaded = _simulated_training_case(model_key)
    engine, service, artifact_store = _build_durable(db_path)
    try:
        application = _data_origin_application(service, artifact_store, loaded)
        for data_origin in origins:
            application.train(
                spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin=data_origin
            )
            label = data_origin.upper()
            _assert_recorded_data_origin(db_path, spec.model_name, label)
            assert [
                record.metadata["data_origin"]
                for record in artifact_store.list_artifacts_for_version(spec.model_name, "1.0.0")
                if record.kind == "dataset_snapshot"
            ] == [label]
    finally:
        engine.close()


@pytest.mark.parametrize(
    "origins", [("simulated", "real"), ("real", "simulated")], ids=["to-real", "to-simulated"]
)
def test_refused_retrain_never_relabels_the_registered_candidate(
    db_path, origins: tuple[str, str]
) -> None:
    """A refit with another artifact is refused: the old artifact keeps its own label."""
    spec, loaded = _simulated_training_case("avm-liquidity")
    engine, service, artifact_store = _build_durable(db_path)
    try:
        application = _data_origin_application(service, artifact_store, loaded)
        first, second = origins
        application.train(spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin=first)
        with pytest.raises(ModelReadyDataError, match="immutable artifact"):
            application.train(
                spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin=second
            )
        receipt = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")
        assert not receipt.passed
        assert receipt.calibration_summary["data_origin"] == second.upper()
    finally:
        engine.close()
    _assert_recorded_data_origin(db_path, spec.model_name, first.upper())


def assert_opening_only_cohort_registry_gaps(connection, bundle, db_path: str) -> dict:
    """Read the actual 360-store backfill DB; never substitute the 3-row cohort.

    Called after the official CLI replay/640-lineage assertions in the PG test.
    Opening authority is present, but that does not create geography, settled
    order windows, eligible training rows, or a registered model.
    """
    client = _PsycopgInstallationClient(connection)
    ModelReadyViewInstaller(client).install()
    counts = client.query_one(
        ELIGIBILITY_PREREQUISITE_SQL + " WHERE store.tenant_id = ?",
        (bundle.sitescore_spec.tenant_id,),
    )
    assert counts["total_store_rows"] == counts["stores_with_opened_on"] == 360
    assert counts["stores_missing_address"] == counts["stores_missing_format"] == 360
    assert counts["successful_twd_transaction_rows"] == 0
    assert counts["sitescore_anchor_prerequisite_rows"] == counts["heatzone_cell_prerequisite_rows"] == 0
    source = PostgresModelReadySource(client)
    start = min(opened for _, _, opened in bundle.schedule)
    end = max(opened for _, _, opened in bundle.schedule) + timedelta(days=1)
    bounds = DataBounds(
        start=datetime.combine(start, datetime.min.time(), tzinfo=UTC),
        end=datetime.combine(end, datetime.min.time(), tzinfo=UTC), max_rows=1000,
    )
    gaps = {"label": "SIMULATED", "opening_store_count": 360, "prerequisites": counts, "models": {}}
    engine, service, _ = _build_durable(db_path)
    try:
        for model_key in ("sitescore", "heatzone"):
            spec = MODEL_SPECS[model_key]
            inventory = source.inventory(spec)
            assert inventory.eligible_row_count == inventory.labeled_row_count == 0
            assert not inventory.ready
            with pytest.raises(ModelReadyDataError, match="not trainable; missing eligible labeled rows") as failure:
                source.load(spec, bounds)
            durable = service.repository.list_model_versions(spec.model_name)
            remote = service.registry._require_client().search_model_versions(
                f"name = '{spec.model_name}'"
            )
            assert not durable and not remote
            gaps["models"][model_key] = {
                "relation": spec.relation, "inventory": inventory.to_dict(),
                "load_failure": str(failure.value),
                "eligible_rows": inventory.eligible_row_count, "minimum_training_rows": spec.minimum_rows,
                "durable_versions": len(durable), "mlflow_versions": len(remote),
                "missing": ["POINT_IN_TIME_GEOGRAPHY", "STORE_FORMAT", "AUTHORITATIVE_ORDER_WINDOWS",
                            "TRAINING_DATASET", "TRAINED_ARTIFACT", "REGISTRY_VERSION"],
            }
    finally:
        engine.close()
    Path(db_path).with_suffix(".gaps.json").write_text(
        json.dumps(gaps, sort_keys=True, indent=2), encoding="utf-8",
    )
    return gaps


@pytest.mark.requires_live_env
@pytest.mark.parametrize("cohort", ("empty", "excluded", "unlabeled", "labeled", "enough", "blocked"))
def test_inventory_cli_exposes_scoped_counts_without_mutation(
    inventory_source, cohort, monkeypatch, capsys,
) -> None:
    spec, client, seed = inventory_source
    count = spec.minimum_rows if cohort == "enough" else 1
    if cohort != "empty":
        seed(*[{
            "is_training_eligible": cohort != "excluded",
            spec.label_column: None if cohort == "unlabeled" else 100,
        } for _ in range(count)])
    if cohort == "blocked":
        client.execute(
            "UPDATE model_ready.view_contracts SET training_enabled = false, "
            "blocked_reason = 'UPSTREAM_NOT_ADMITTED'"
        )
    # Validation sees test-only settings; the resource builder below is the only
    # resource boundary, so no network, GCS, training or registry calls occur.
    for key, value in {
        "ODAY_DATABASE_URL": "postgresql://inventory-test@inventory.invalid/isolated",
        "MLFLOW_TRACKING_URI": "https://registry.invalid",
        "ODP_MODEL_ARTIFACT_ROOT": "gs://inventory-test/isolated",
        "ODP_RELEASE_COMMIT_SHA": "a" * 40,
        "ODP_MODEL_TRAINING_ACTOR": "inventory-test",
    }.items():
        monkeypatch.setenv(key, value)
    application = BoundedModelTrainingRelease(
        source=PostgresModelReadySource(client), service=None, artifact_store=None,
        git_sha="a" * 40, actor="inventory-test",
    )
    closed = []
    resources = SimpleNamespace(application=application, close=lambda: closed.append(True))
    code = release_main(["inventory", "--model", spec.key], resource_builder=lambda _: resources)
    output = capsys.readouterr()
    assert not output.err
    result = json.loads(output.out)
    assert result["dry_run"] is True
    assert result["status"] == ("ready" if cohort == "enough" else "not-ready")
    assert code == (0 if cohort == "enough" else 2)
    assert closed == [True]
    item, = result["models"]
    assert item["ready"] is (cohort in ("labeled", "enough"))
    assert item["trainable"] is (cohort == "enough")
    assert item["minimum_rows_satisfied"] is (cohort == "enough")
    assert item["blocked_reason"] == ("UPSTREAM_NOT_ADMITTED" if cohort == "blocked" else None)
    assert item["total_row_count"] == (None if cohort == "blocked" else 0 if cohort == "empty" else count)
    assert item["ineligible_row_count"] == (None if cohort == "blocked" else int(cohort == "excluded"))
    assert item["unknown_eligibility_row_count"] == (None if cohort == "blocked" else 0)
    assert item["eligible_unlabeled_row_count"] == (None if cohort == "blocked" else int(cohort == "unlabeled"))
    assert len(client.stats_calls) == (0 if cohort == "blocked" else 1)


@pytest.mark.requires_live_env
def test_installed_inventory_keeps_release_receipt_contract(intake_blank_db, tmp_path) -> None:
    """Installed PG16 inventory binds a version-2 receipt without rewriting version 1."""
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _seed_point_in_time_history(connection)
        installer_client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(installer_client).install()
    installed_sha = installed["sql_sha256"]

    with _inventory_adapter(intake_blank_db, "engine") as (engine, _):
        source = PostgresModelReadySource(engine)
        with pytest.raises(ValueError, match="cannot replace"):
            build_receipt(
                source,
                inventory_version="SIMULATED-isolated-inventory",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        before = datetime.fromisoformat(engine.query_one("SELECT clock_timestamp() AS t")["t"])
        receipt = build_receipt(source, inventory_version="SIMULATED-isolated-inventory")
        after = datetime.fromisoformat(engine.query_one("SELECT clock_timestamp() AS t")["t"])
        expected = {}
        for model_key in ("forecastops", "sitescore", "heatzone"):
            spec = MODEL_SPECS[model_key]
            expected[model_key] = engine.query_one(
                f"SELECT count(*) AS total, "
                f"count(*) FILTER (WHERE is_training_eligible IS TRUE) AS eligible, "
                f"count({spec.label_column}) FILTER (WHERE is_training_eligible IS TRUE) AS labeled, "
                f"min({spec.temporal_column}) FILTER (WHERE is_training_eligible IS TRUE "
                f"AND {spec.label_column} IS NOT NULL) AS temporal_min, "
                f"max({spec.temporal_column}) FILTER (WHERE is_training_eligible IS TRUE "
                f"AND {spec.label_column} IS NOT NULL) AS temporal_max "
                f"FROM {spec.relation} WHERE view_name = ? AND view_version = ?",
                (spec.relation.split(".")[1], spec.expected_view_version),
            )

    assert receipt["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert before <= datetime.fromisoformat(receipt["observed_at"]) <= after
    assert receipt["observation"]["clock"] == "DATABASE"
    assert receipt["observation"]["isolation"] == "repeatable read"
    assert isinstance(receipt["observation"]["snapshot"], str) and receipt["observation"]["snapshot"]
    assert receipt["source_origin"] == "UNKNOWN"
    assert receipt["row_scope"] == ROW_SCOPE
    assert receipt["auto_seeded"] is False
    assert set(receipt["capabilities"]) == set(PRODUCTION_CAPABILITIES)

    expected_capability_keys = {
        "relation",
        "view_version",
        "expected_view_version",
        "installer_sha256",
        "measurement_status",
        "blocked_reason",
        "observed_count",
        "eligible_count",
        "total_row_count",
        "ineligible_row_count",
        "unknown_eligibility_row_count",
        "eligible_unlabeled_row_count",
        "quality_measured_row_count",
        "source_snapshot_count",
        "source_snapshot_sha256",
        "temporal_min",
        "temporal_max",
    }
    for model_key, capability in receipt["capabilities"].items():
        assert set(capability) == expected_capability_keys
        assert capability["relation"] == MODEL_SPECS[model_key].relation
        assert capability["view_version"] == MODEL_SPECS[model_key].expected_view_version
        assert capability["expected_view_version"] == MODEL_SPECS[model_key].expected_view_version
        assert capability["installer_sha256"] == installed_sha
        assert receipt_release_refusal(receipt, model_key) is not None

    avm = receipt["capabilities"]["avm"]
    assert avm["measurement_status"] == "NOT_QUERIED"
    assert avm["blocked_reason"] == "MATURE_REALIZED_TRANSACTION_OUTCOME_RELATION_MISSING"
    assert avm["observed_count"] is None
    assert avm["eligible_count"] is None
    assert avm["total_row_count"] is None
    assert avm["temporal_min"] is None
    assert avm["temporal_max"] is None
    assert avm["source_snapshot_sha256"] is None
    assert receipt_release_refusal(receipt, "avm") == "MODEL_READY_MEASUREMENT_NOT_QUERIED"

    for model_key in ("forecastops", "sitescore", "heatzone"):
        capability = receipt["capabilities"][model_key]
        row = expected[model_key]
        expected_min = (
            None
            if row["temporal_min"] is None
            else (
                row["temporal_min"].isoformat()
                if isinstance(row["temporal_min"], datetime)
                else str(row["temporal_min"])
            )
        )
        expected_max = (
            None
            if row["temporal_max"] is None
            else (
                row["temporal_max"].isoformat()
                if isinstance(row["temporal_max"], datetime)
                else str(row["temporal_max"])
            )
        )
        assert capability["measurement_status"] == "COMPLETE"
        # Inventory is unbounded: the three-row training fixture is not its denominator.
        assert capability["total_row_count"] == row["total"]
        assert capability["eligible_count"] == row["eligible"]
        assert capability["observed_count"] == row["labeled"]
        assert capability["temporal_min"] == expected_min
        assert capability["temporal_max"] == expected_max
        expected_reason = (
            "MODEL_READY_QUALITY_UNMEASURED"
            if capability["observed_count"] and capability["quality_measured_row_count"] == 0
            else None
        )
        assert capability["blocked_reason"] == expected_reason
        assert receipt_release_refusal(receipt, model_key) == (
            expected_reason or "MODEL_READY_SOURCE_UNKNOWN"
        )
        if row["labeled"] > 0:
            assert capability["temporal_min"] is not None
            assert capability["temporal_max"] is not None
            assert capability["source_snapshot_count"] > 0
            assert capability["source_snapshot_sha256"] is not None
        else:
            assert capability["temporal_min"] is None
            assert capability["temporal_max"] is None
            assert capability["source_snapshot_count"] == 0
            assert capability["source_snapshot_sha256"] is None

    for model_key in ("sitescore", "heatzone"):
        assert expected[model_key]["eligible"] > 0
        assert expected[model_key]["labeled"] > 0

    path = tmp_path / "inventory-receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert load_model_ready_receipt(path) == receipt

    historical = load_model_ready_receipt()
    assert historical["schema_version"] == 1
    assert set(historical["capabilities"]) == set(PRODUCTION_CAPABILITIES)
    assert all(
        set(item) == {"relation", "view_version", "observed_count", "eligible_count"}
        for item in historical["capabilities"].values()
    )


@pytest.fixture
def geographic_source(intake_blank_db, model_key: str):
    """Real installed SQL -> load -> prepare; only THREE eligible rows per model.

    This causal source cohort is separate from the 360 opening-only cohort.
    The expected ledger comes from the named source records, not from rebuilding
    the prepared rows (or echoing a query of the view being checked).
    """
    spec = MODEL_SPECS[model_key]
    namespace = UUID("f58c8d6c-baa1-4e58-9984-383fb725cd8a")
    start = datetime(2025, 4, 1, tzinfo=UTC)
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    bounds = DataBounds(start=start, end=start + timedelta(days=1), max_rows=100)
    source_inventory = [
        {
            "tenant": str(uuid5(namespace, f"tenant:{name}")),
            "store": str(uuid5(namespace, f"store:{name}:{role}")),
            "source_store_id": f"SIMULATED-{name}-{role}",
            "opened_on": ORIGIN if role == "target" else datetime(2024, 1, 1).date(),
        }
        for name in ("a", "b", "c") for role in ("prior", "target")
    ]
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _seed_point_in_time_history(connection)
        for item in source_inventory:
            connection.execute(
                "UPDATE core.stores SET source_store_id = %s WHERE store_id = %s",
                (item["source_store_id"], item["store"]),
            )
        actual_inventory = {
            (str(tenant), str(store), source_store, opened)
            for tenant, store, source_store, opened in connection.execute(
                "SELECT tenant_id, store_id, source_store_id, opened_on FROM core.stores"
            )
        }
        assert actual_inventory == {
            (item["tenant"], item["store"], item["source_store_id"], item["opened_on"])
            for item in source_inventory
        }
        # Read historical spatial scope from the source, not today's mutable
        # address or the prepared row. The future move must remain invisible.
        source_h3 = {
            (str(tenant), str(store)): h3
            for tenant, store, h3 in connection.execute(
                """SELECT DISTINCT ON (g.tenant_id, g.store_id)
                          g.tenant_id, g.store_id, g.h3_res_9
                   FROM data_plane.place_geography g
                   JOIN data_plane.ingestion_runs r ON r.run_id = g.run_id
                   WHERE g.valid_from < %s AND g.observed_at < %s
                     AND r.finished_at < %s AND r.status = 'SUCCEEDED'
                   ORDER BY g.tenant_id, g.store_id, g.valid_from DESC, g.observed_at DESC""",
                (start, start, start),
            )
        }
        assert source_h3 == {(item["tenant"], item["store"]): H3_INDEX for item in source_inventory}
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)
        loaded = replace(source.load(spec, bounds), as_of_time=cutoff)
        prepared = prepare_model_rows(spec, loaded)
        replay = prepare_model_rows(spec, replace(source.load(spec, bounds), as_of_time=cutoff))
        assert prepared == replay
        # The formal preparation path rejects future origins before admission.
        future = dict(loaded.rows[0], prediction_origin_time=cutoff + timedelta(hours=1))
        with pytest.raises(ModelReadyDataError, match="must not exceed training as_of_time"):
            prepare_model_rows(spec, replace(loaded, rows=(future,)))

    expected = {}
    for name, amount in (("a", 900.0), ("b", 200_000.0), ("c", 0.0)):
        tenant = str(uuid5(namespace, f"tenant:{name}"))
        target = str(uuid5(namespace, f"store:{name}:target"))
        key = (
            f"{tenant}:{target}:{start.isoformat()}" if model_key == "sitescore"
            else f"{tenant}:{H3_INDEX}:2025-04-01:{start.isoformat()}"
        )
        # Identity and order snapshots in the source ledger. No future move
        # or other tenant may contaminate this set, including zero outcomes.
        names = [f"snapshot:{name}:prior:core.stores", f"geography:{name}:prior:initial", f"snapshot:{name}-prior"]
        if model_key == "sitescore" or name != "c":
            names += [f"snapshot:{name}:target:core.stores", f"geography:{name}:target:initial"]
        if name != "c":
            names += [f"snapshot:{name}-label"]
        expected[key] = {
            "tenant": tenant,
            "h3_index": source_h3[(tenant, target)],
            "sources": {str(uuid5(namespace, source_name)) for source_name in names}
            | {f"postgres:{spec.relation}:sha256:{loaded.query_sha256}"},
            "label": amount,
            "maturity": start + timedelta(days=90 if model_key == "sitescore" else 28),
        }
    assert len(loaded.rows) == len(prepared) == len(expected) == 3
    return {
        "rows": [row.mapping for row in prepared],
        "expected": expected,
        "cutoff": cutoff,
        "origin": start,
    }


def _prepare_spec_candidate(
    service: LearningHubService,
    artifact_store: DurableArtifactStore,
    *,
    model_key: str,
    version: str,
    rows: list[dict[str, object]],
) -> tuple[ModelVersion, object, object, ValidationRun]:
    spec = MODEL_SPECS[model_key]
    snapshot = service.register_dataset_snapshot(rows, dataset_snapshot_id=None)
    policy = default_model_performance_drift_policy()
    # Deterministic lifecycle inputs, not fitted-model quality measurements.
    # The source cohort is below minimum_rows=200; do not inflate its count.
    metrics = {"normalized_mae": 0.14, "p80_coverage": 0.80}
    segment = str(rows[0]["features"][spec.segment_column])
    baseline_metrics = {"normalized_mae": 0.22, "p80_coverage": 0.72}
    thresholds = (
        MetricThreshold("normalized_mae", max_value=spec.max_normalized_mae),
        MetricThreshold("p80_coverage", min_value=spec.min_p80_coverage),
    )
    validation = service.validate_candidate(
        model_name=spec.model_name,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        thresholds=thresholds,
        segment_metrics=(
            SegmentMetric(
                segment_name=spec.segment_column,
                segment_value=segment,
                metrics={"normalized_mae": 0.14},
                record_count=len(rows),
            ),
        ),
        calibration_summary={"p80_coverage": 0.80},
        decision_policy=policy,
    )
    assert validation.passed
    service.evaluate_backtest(
        model_name=spec.model_name,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="sha-sitescore-seed-001",
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        thresholds=thresholds,
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.80},
    )
    payload = f"{spec.model_name}::{version}::{snapshot.dataset_snapshot_id}".encode()
    record = artifact_store.put_artifact(
        model_name=spec.model_name,
        version=version,
        kind=ArtifactKind.MODEL,
        data=payload,
        content_type="application/octet-stream",
        metadata={"dataset_snapshot_id": snapshot.dataset_snapshot_id},
    )
    card = ModelCard(
        model_name=spec.model_name,
        model_version=version,
        owner="ml-platform",
        risk_level=ModelRiskLevel.R4,
        intended_use=spec.intended_use,
        not_intended_use=spec.not_intended_use,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        validation_run_id=validation.validation_run_id,
        feature_set_id=spec.feature_set_id,
        label_set_id=spec.label_set_id,
        training_period="2025-04-01/2025-06-30",
        validation_period="SIMULATED lifecycle metrics; no training/holdout executed",
        algorithm=spec.algorithm,
        baseline="temporal_training_mean",
        metrics_summary=metrics,
        segment_metrics=(
            {"segment_name": spec.segment_column, "segment_value": segment, "normalized_mae": 0.14},
        ),
        calibration_summary={"p80_coverage": 0.80},
        explainability_method="model-native-feature-attribution",
        limitations=("SIMULATED 3-row SQL cohort; registry lifecycle only, not model quality",),
        known_biases=("small sample simulated cohort",),
        rollback_conditions=("normalized_mae exceeds threshold",),
        approvals=(ModelCardApproval(approver="reviewer-a", role="model-review-board"),),
    )
    mv = ModelVersion(
        model_name=spec.model_name,
        version=version,
        artifact_uri=record.uri,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        feature_schema_version=spec.feature_schema_version,
        label_version=spec.label_version,
        metrics=metrics,
        run_id=f"sim-run-{model_key}-{version}",
        git_sha="sha-sitescore-seed-001",
        monitoring_config={"artifact_sha256": record.content_digest},
    )
    registered = service.register_model_version(
        model_version=mv,
        model_card=card,
        validation_run=validation,
    )
    return registered, record, snapshot, validation


def _verify_registry_readback_against_source(
    repo: DurableLearningHubRepository,
    registry: MlflowRegistryAdapter,
    raw,
    *,
    model_key: str,
    version: str,
    source,
    expected_snapshot_id: str,
    expected_artifact_digest: str,
    expected_validation_run_id: str,
    release: ModelReleaseDecision | None = None,
):
    """Reconcile persisted model evidence with its source and its own version.

    Every object is reread from durable storage. ``release`` is the decision
    returned by the release command: once given, the governance projection is
    rebuilt from the reread card and validation run, never from the projection
    under test, and must match both the durable version and the MLflow tags.
    """
    spec = MODEL_SPECS[model_key]
    expected = source["expected"]

    durable = repo.get_model_version(spec.model_name, version)
    remote = registry._to_domain(raw)
    card = repo.get_model_card(spec.model_name, version)
    if durable is None or card is None:
        raise ValueError(f"missing durable model version or card for {spec.model_name}:{version}")
    validation = repo.get_validation_run(card.validation_run_id)
    if validation is None or not validation.passed:
        raise ValueError(f"missing passed validation run for {spec.model_name}:{version}")
    # Versions may share one dataset snapshot, so a passing run on the same
    # dataset is not evidence for this version.
    for owner, name, model_version in (
        ("durable model", durable.model_name, durable.version),
        ("MLflow model", remote.model_name, remote.version),
        ("model card", card.model_name, card.model_version),
        ("validation run", validation.model_name, validation.model_version),
    ):
        if (name, model_version) != (spec.model_name, version):
            raise ValueError(
                f"{owner} belongs to {name}:{model_version}, not {spec.model_name}:{version}"
            )
    if not (card.validation_run_id == validation.validation_run_id == expected_validation_run_id):
        raise ValueError(
            f"validation_run_id mismatch for {spec.model_name}:{version}: "
            f"{card.validation_run_id} != {expected_validation_run_id}"
        )

    persisted_dataset = repo.get_dataset_snapshot(durable.dataset_snapshot_id)
    if persisted_dataset is None:
        raise ValueError(
            f"missing dataset snapshot {durable.dataset_snapshot_id} for {spec.model_name}:{version}"
        )

    actual_keys = {record.entity_id for record in persisted_dataset.records}
    if actual_keys != set(expected) or len(persisted_dataset.records) != len(expected):
        raise ValueError(f"source entity/time inventory mismatch for {spec.model_name}:{version}")
    expected_sources = set().union(*(item["sources"] for item in expected.values()))
    if set(persisted_dataset.source_snapshot_ids) != expected_sources:
        raise ValueError(f"source snapshot/version mismatch for {spec.model_name}:{version}")
    for record in persisted_dataset.records:
        item = expected[record.entity_id]
        if set(record.source_snapshot_ids) != item["sources"]:
            raise ValueError("per-entity source snapshot/version mismatch")
        if str(record.features["tenant_id"]) != item["tenant"]:
            raise ValueError("tenant inventory mismatch")
        if record.features.get("h3_index") != item["h3_index"]:
            raise ValueError("source H3 scope mismatch")
        if record.labels != {spec.label_name: item["label"]}:
            raise ValueError("source label mismatch")
        if (record.prediction_origin_time != source["origin"]
                or record.label_maturity_time != item["maturity"]
                or record.training_as_of_time != source["cutoff"]):
            raise ValueError("source observation window mismatch")
        if "horizon_weeks" in record.features:
            raise ValueError("fabricated geographic horizon")

    observed_dataset_ids = {
        "durable": durable.dataset_snapshot_id,
        "remote": remote.dataset_snapshot_id,
        "mlflow_tag": raw.tags.get(registry._tag("dataset_snapshot_id")),
        "model_card": card.dataset_snapshot_id,
        "validation": validation.dataset_snapshot_id,
    }
    if any(value != expected_snapshot_id for value in observed_dataset_ids.values()):
        raise ValueError(
            f"dataset_snapshot_id mismatch for {spec.model_name}:{version}: "
            f"{observed_dataset_ids} != {expected_snapshot_id}"
        )

    if persisted_dataset.view_versions != {spec.relation.removeprefix('model_ready.'): spec.expected_view_version}:
        raise ValueError(f"unexpected view versions: {persisted_dataset.view_versions}")
    if raw.tags.get(registry._tag("artifact_sha256")) != expected_artifact_digest:
        raise ValueError("artifact_sha256 tag mismatch")
    governance = release_governance_values(durable)
    if release is None:
        if any(governance.values()):
            raise ValueError(f"unreleased {spec.model_name}:{version} carries release governance")
    else:
        expected_governance = {
            "release_id": release.release_id,
            "release_revision": str(release.release_revision),
            "approval_id": release.approval_id,
            "release_scope": release.scope,
            "requested_by": release.requested_by,
            "release_approved_by": release.approved_by,
            "model_card_checksum": _model_card_checksum(card),
            "validation_run_id": validation.validation_run_id,
            "validation_status": validation.status.value,
        }
        drift = sorted(
            key for key, value in expected_governance.items() if governance[key] != value
        )
        if release.to_version != version or drift:
            raise ValueError(f"release governance mismatch for {spec.model_name}:{version}: {drift}")
        registry.assert_release_governance(
            model_name=spec.model_name, version=version, expected=expected_governance,
        )
    # The runtime loads MLflow's JSON config, which the top-level tags checked
    # above do not cover, and admission compares it whole with the durable one.
    remote_governance = release_governance_values(remote)
    remote_drift = sorted(
        key for key, value in governance.items() if remote_governance[key] != value
    )
    if remote_drift:
        raise ValueError(
            f"remote governance mismatch for {spec.model_name}:{version}: {remote_drift}"
        )
    if dict(remote.monitoring_config) != dict(durable.monitoring_config):
        raise ValueError(f"remote monitoring_config mismatch for {spec.model_name}:{version}")
    return durable, remote, card, validation, persisted_dataset


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_sitescore_and_heatzone_dual_registry_readback_survives_restart(
    geographic_source,
    db_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://external-shared-mlflow.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://external-shared-registry.invalid")
    mlflow_uri = _mlflow_sqlite_uri(db_path)

    spec = MODEL_SPECS[model_key]
    version = "sim-202612-v1"
    rows = geographic_source["rows"]

    engine1, service1, artifacts1 = _build_durable(db_path)
    try:
        registry1 = service1.registry
        assert isinstance(registry1, MlflowRegistryAdapter)
        assert registry1.tracking_uri == mlflow_uri
        assert registry1._require_client().tracking_uri == mlflow_uri
        assert registry1._require_client()._registry_uri == mlflow_uri

        registered, record, dataset_snapshot, validation = _prepare_spec_candidate(
            service1,
            artifacts1,
            model_key=model_key,
            version=version,
            rows=rows,
        )
        assert registered.stage is ModelStage.DEV
        assert not registered.aliases
        assert dataset_snapshot.entity_count == 3
        # Exact replay binds the same keys, query lineage, and mature windows.
        replay = service1.register_dataset_snapshot(rows)
        assert replay.dataset_snapshot_id == dataset_snapshot.dataset_snapshot_id
        assert replay.records == dataset_snapshot.records
        assert _mlflow_db_path(db_path).is_file()
        assert _mlflow_db_path(db_path).parent == tmp_path
    finally:
        engine1.close()

    # Simulated restart: reopen durable SQLite + local MLflow SQLite backend with external env still set.
    engine2, service2, artifacts2 = _build_durable(db_path)
    try:
        assert os.environ["MLFLOW_TRACKING_URI"] == "https://external-shared-mlflow.invalid"
        assert os.environ["MLFLOW_REGISTRY_URI"] == "https://external-shared-registry.invalid"
        repo = service2.repository
        registry = service2.registry
        assert isinstance(registry, MlflowRegistryAdapter)
        assert registry.tracking_uri == mlflow_uri
        assert registry._require_client().tracking_uri == mlflow_uri
        assert registry._require_client()._registry_uri == mlflow_uri

        match = registry._find_model_version(spec.model_name, version)
        assert match is not None
        fresh_client = MlflowClient(tracking_uri=mlflow_uri, registry_uri=mlflow_uri)
        raw = fresh_client.get_model_version(spec.model_name, str(match.version))

        durable, remote, card, _validation, persisted_dataset = (
            _verify_registry_readback_against_source(
                repo,
                registry,
                raw,
                model_key=model_key,
                version=version,
                source=geographic_source,
                expected_snapshot_id=dataset_snapshot.dataset_snapshot_id,
                expected_artifact_digest=record.content_digest,
                expected_validation_run_id=validation.validation_run_id,
            )
        )
        assert persisted_dataset.entity_count == 3
        assert durable.stage == remote.stage == ModelStage.DEV
        assert raw.status == "READY"
        assert raw.current_stage == "None"
        assert not raw.aliases and not durable.aliases
        for field in (
            "model_id",
            "artifact_uri",
            "dataset_snapshot_id",
            "feature_schema_version",
            "label_version",
            "metrics",
            "run_id",
            "git_sha",
        ):
            assert getattr(durable, field) == getattr(remote, field)
        assert raw.source == durable.artifact_uri
        assert raw.run_id and raw.run_id == raw.tags[registry._tag("mlflow_run_id")]
        assert card.is_complete and card.dataset_snapshot_id == durable.dataset_snapshot_id
        assert artifacts2.verify(record.artifact_id)
    finally:
        engine2.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_geographic_readback_rejects_same_count_identity_and_source_corruption(
    geographic_source, db_path: str, model_key: str,
) -> None:
    spec = MODEL_SPECS[model_key]
    engine, service, artifacts = _build_durable(db_path)
    try:
        version, artifact, snapshot, validation = _prepare_spec_candidate(
            service, artifacts, model_key=model_key, version="sim-source-check",
            rows=geographic_source["rows"],
        )
        registry = service.registry
        raw = registry._find_model_version(spec.model_name, version.version)
        original = snapshot.records[0]
        for damaged, message in (
            (replace(original, entity_id="wrong-tenant:wrong-store-or-cell:wrong-date"), "entity/time inventory"),
            (replace(original, source_snapshot_ids=("wrong-source-v1",)), "source snapshot/version"),
            (replace(original, features={**original.features, "tenant_id": "other-tenant"}), "tenant inventory"),
            (replace(original, features={**original.features, "h3_index": FUTURE_H3_INDEX}), "source H3 scope"),
            (replace(original, labels={spec.label_name: -1.0}), "source label"),
        ):
            # Simulate durable corruption with identical row count and matching
            # model/card/MLflow dataset IDs: comparing the two registries alone
            # must not be mistaken for source reconciliation.
            service.repository.save_dataset_snapshot(replace(
                snapshot, records=(damaged, *snapshot.records[1:]),
            ))
            with pytest.raises(ValueError, match=message):
                _verify_registry_readback_against_source(
                    service.repository, registry, raw, model_key=model_key,
                    version=version.version, source=geographic_source,
                    expected_snapshot_id=snapshot.dataset_snapshot_id,
                    expected_artifact_digest=artifact.content_digest,
                    expected_validation_run_id=validation.validation_run_id,
                )
        service.repository.save_dataset_snapshot(snapshot)
    finally:
        engine.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_real_geographic_rows_reject_ten_admission_counterexamples_without_traces(
    geographic_source, db_path: str, model_key: str,
) -> None:
    row = geographic_source["rows"][0]
    origin, maturity = row["prediction_origin_time"], row["label_maturity_time"]
    corruptions = [
        {"label_maturity_time": maturity - timedelta(microseconds=1)},
        {"label_maturity_time": row["feature_snapshot_time"]},
        {"label_maturity_time": None},
        {"training_as_of_time": maturity - timedelta(microseconds=1)},
        {"training_as_of_time": None},
        {"prediction_origin_time": row["training_as_of_time"] + timedelta(days=1)},
        {"view_version": "v1", "features": {**row["features"], "horizon_weeks": 52}},
        {"labels": {"wrong_label": 100}},
        {"feature_snapshot_time": origin + timedelta(seconds=1)},
        {"features": {**row["features"], "available_from": origin}},
        *({"labels": {MODEL_SPECS[model_key].label_name: value}}
          for value in (None, "", float("nan"), float("inf"), -float("inf"))),
    ]
    # The formal preparation keeps features strictly before origin with real
    # lineage; the API snapshot gate must refuse equal time and absent sources.
    assert row["feature_snapshot_time"] < origin and row["source_snapshot_ids"]
    rejected_rows = [{**row, **corruption} for corruption in corruptions]
    # The real prepared row carries the formal query marker plus raw source
    # snapshot UUIDs. Stripping every raw UUID leaves only the marker, which
    # identifies the SQL query, not a source; the API snapshot gate must refuse
    # it exactly as prepare_model_rows does.
    query_marker = f"postgres:{MODEL_SPECS[model_key].relation}:sha256:"
    markers = [source for source in row["source_snapshot_ids"] if source.startswith(query_marker)]
    actual_sources = [source for source in row["source_snapshot_ids"] if source not in markers]
    assert len(markers) == 1 and actual_sources
    rejected_rows += [
        {**row, "feature_snapshot_time": origin},
        {key: value for key, value in row.items() if key != "source_snapshot_ids"},
        {**row, "source_snapshot_ids": []},
        {**row, "source_snapshot_ids": markers},
    ]
    pit_rejections = len(rejected_rows)
    # Raw types that must never be stringified into a source identifier.
    rejected_rows += [
        {**row, "source_snapshot_ids": sources}
        for sources in ([[]], [False], [markers], [*actual_sources, []], [*actual_sources, False])
    ]
    engine, service, _artifacts = _build_durable(db_path)
    try:
        for index, rejected in enumerate(rejected_rows):
            snapshot_id = f"rejected-{model_key}-{index}"
            expected_error = PointInTimeViolation if index < pit_rejections else DatasetSnapshotError
            with pytest.raises(expected_error):
                service.register_dataset_snapshot([rejected], dataset_snapshot_id=snapshot_id)
            assert service.repository.get_dataset_snapshot(snapshot_id) is None
        # Valid single actual source and the normal mixed lineage stay admitted.
        for suffix, sources in (("single", actual_sources[:1]), ("mixed", row["source_snapshot_ids"])):
            admitted = service.register_dataset_snapshot(
                [{**row, "source_snapshot_ids": sources}],
                dataset_snapshot_id=f"admitted-{model_key}-{suffix}",
            )
            assert set(admitted.source_snapshot_ids) == set(sources)
        assert not service.repository.list_model_versions(MODEL_SPECS[model_key].model_name)
        assert not service.registry._require_client().search_registered_models()
    finally:
        engine.close()
    engine2, service2, _ = _build_durable(db_path)
    try:
        assert all(service2.repository.get_dataset_snapshot(f"rejected-{model_key}-{index}") is None
                   for index in range(len(rejected_rows)))
        assert all(service2.repository.get_dataset_snapshot(f"admitted-{model_key}-{suffix}")
                   is not None for suffix in ("single", "mixed"))
        assert not service2.repository.list_model_versions(MODEL_SPECS[model_key].model_name)
        assert not service2.registry._require_client().search_registered_models()
    finally:
        engine2.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_released_readback_rejects_cross_version_validation_on_shared_snapshot(
    geographic_source, db_path: str, monkeypatch: pytest.MonkeyPatch, model_key: str,
) -> None:
    spec = MODEL_SPECS[model_key]
    engine, service, artifacts = _build_durable(db_path)
    enable_model_publish(service, tenant_id="tenant-modeling")
    try:
        v1, record1, snapshot1, validation1 = _prepare_spec_candidate(
            service, artifacts, model_key=model_key, version="sim-shared-v1",
            rows=geographic_source["rows"],
        )
        v2, _record2, snapshot2, validation2 = _prepare_spec_candidate(
            service, artifacts, model_key=model_key, version="sim-shared-v2",
            rows=geographic_source["rows"],
        )
        # The dangerous case: only the version separates two passing runs.
        assert snapshot1.dataset_snapshot_id == snapshot2.dataset_snapshot_id
        assert validation1.passed and validation2.passed
        assert validation1.validation_run_id != validation2.validation_run_id
        release_v1 = _historical_release(
            service, monkeypatch, model_key=model_key,
            model_name=spec.model_name, version=v1.version,
            release_type=ReleaseType.FULL, reason="promote validated v1",
            approval_id=f"approval-{model_key}-shared-v1", rollback_target=v1.version,
            monitoring_window="48h", success_criteria=("mae within threshold",),
            fail_criteria=("mae regresses",), correlation_id=f"corr-{model_key}-shared-v1",
        )
        _assert_disabled_model_rejects_new_releases(
            service,
            model_key=model_key,
            version=v2.version,
            rollback_target=v1.version,
        )
    finally:
        engine.close()

    def read_back():
        """Restart: reconcile only what storage and MLflow return."""
        reopened, restarted, _ = _build_durable(db_path)
        try:
            registry = restarted.registry
            result = _verify_registry_readback_against_source(
                restarted.repository, registry,
                registry._find_model_version(spec.model_name, v1.version),
                model_key=model_key, version=v1.version, source=geographic_source,
                expected_snapshot_id=snapshot1.dataset_snapshot_id,
                expected_artifact_digest=record1.content_digest,
                expected_validation_run_id=validation1.validation_run_id,
                release=release_v1,
            )
            production = restarted.repository.get_alias(spec.model_name, ModelAlias.PRODUCTION)
            assert production is not None and production.version == v1.version
            return result
        finally:
            reopened.close()

    def api_versions() -> dict[str, dict[str, object]]:
        """The product's own model readback, over the same persisted state."""
        reopened, restarted, _ = _build_durable(db_path)
        try:
            app = create_app(learninghub_repository=restarted.repository)
            response = TestClient(app, headers=auth_headers(Role.MODEL_OWNER)).get(
                f"/api/v1/learninghub/models/{spec.model_name}"
            )
            assert response.status_code == 200, response.text
            return {item["version"]: item for item in response.json()["versions"]}
        finally:
            reopened.close()

    def persist(*saves) -> None:
        reopened, restarted, _ = _build_durable(db_path)
        try:
            for method, value in saves:
                getattr(restarted.repository, method)(value)
        finally:
            reopened.close()

    durable, _remote, card, validation, _dataset = read_back()
    assert validation.validation_run_id == validation1.validation_run_id
    assert durable.stage is ModelStage.PRODUCTION
    released = api_versions()
    assert released[v1.version]["validation_run"]["validation_run_id"] == validation1.validation_run_id
    assert released[v2.version]["validation_run"]["validation_run_id"] == validation2.validation_run_id

    # v1's published card now cites v2's passing run on the same snapshot.
    persist(("save_model_card", replace(card, validation_run_id=validation2.validation_run_id)))
    with pytest.raises(ValueError, match=f"validation run belongs to {spec.model_name}:{v2.version}"):
        read_back()
    assert "validation_run" not in api_versions()[v1.version]

    # Another model's run, and a later passing run of v1 that was never the
    # released evidence.
    foreign = replace(validation, validation_run_id="foreign-model-run", model_name="other_model")
    ungoverned = replace(validation, validation_run_id="ungoverned-v1-run")
    for run, message in (
        (foreign, "validation run belongs to other_model"),
        (ungoverned, "validation_run_id mismatch"),
    ):
        persist(
            ("save_validation_run", run),
            ("save_model_card", replace(card, validation_run_id=run.validation_run_id)),
        )
        with pytest.raises(ValueError, match=message):
            read_back()

    # Right run, but the card changed after its checksum was governed.
    persist(("save_model_card", replace(card, owner="someone-else")))
    with pytest.raises(ValueError, match="release governance mismatch.*model_card_checksum"):
        read_back()
    persist(("save_model_card", card))
    read_back()

    # Durable governance, then the MLflow projection, cite v2's run.
    persist(("save_model_version", durable._replace(monitoring_config={
        **durable.monitoring_config, "validation_run_id": validation2.validation_run_id,
    })))
    with pytest.raises(ValueError, match="release governance mismatch.*validation_run_id"):
        read_back()
    persist(("save_model_version", durable))
    read_back()

    # The runtime reads MLflow's JSON config, not the top-level governance tags.
    # Drift only that JSON: the card, durable version, alias and tags all stay v1.
    def write_remote_config(value: str) -> str:
        """Replace v1's JSON config tag and return the previous value."""
        reopened, restarted, _ = _build_durable(db_path)
        try:
            registry = restarted.registry
            raw = registry._find_model_version(spec.model_name, v1.version)
            tag = registry._tag("monitoring_config")
            registry._require_client().set_model_version_tag(
                spec.model_name, str(raw.version), tag, value,
            )
            registry.assert_release_governance(
                model_name=spec.model_name, version=v1.version,
                expected=release_governance_values(durable), alias=ModelAlias.PRODUCTION,
            )
            return raw.tags[tag]
        finally:
            reopened.close()

    config = dict(durable.monitoring_config)
    governed = {key for key, value in release_governance_values(durable).items() if value}
    assert config["validation_run_id"] == validation1.validation_run_id
    assert type(config["release_revision"]) is int
    for drifted, message in (
        ({"validation_run_id": validation2.validation_run_id},
         r"remote governance mismatch.*\['validation_run_id'\]"),
        *(({key: "drifted"}, rf"remote governance mismatch.*\['{key}'\]")
          for key in sorted(governed - {"validation_run_id"})),
        # Equal as a tag value, yet runtime admission compares the typed config.
        ({"release_revision": str(config["release_revision"])},
         "remote monitoring_config mismatch"),
    ):
        original = write_remote_config(json.dumps({**config, **drifted}))
        with pytest.raises(ValueError, match=message):
            read_back()
        write_remote_config(original)
        read_back()

    reopened, restarted, _ = _build_durable(db_path)
    try:
        registry = restarted.registry
        raw = registry._find_model_version(spec.model_name, v1.version)
        registry._require_client().set_model_version_tag(
            spec.model_name, str(raw.version), registry._tag("validation_run_id"),
            validation2.validation_run_id,
        )
    finally:
        reopened.close()
    with pytest.raises(MlflowAliasSynchronizationError, match="disagree.*validation_run_id"):
        read_back()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_alias_pointing_to_wrong_version_and_governance_drift_fail_closed(
    geographic_source,
    db_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://external-shared-mlflow.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://external-shared-registry.invalid")
    mlflow_uri = _mlflow_sqlite_uri(db_path)

    spec = MODEL_SPECS[model_key]
    # Two artifact/model versions over the same real SQL dataset, NOT two
    # fabricated data generations. Opening v1/v2 reconciliation is separate.
    rows = geographic_source["rows"]

    engine, service, artifacts = _build_durable(db_path)
    enable_model_publish(service, tenant_id="tenant-modeling")
    try:
        assert isinstance(service.registry, MlflowRegistryAdapter)
        assert service.registry.tracking_uri == mlflow_uri
        assert service.registry._require_client().tracking_uri == mlflow_uri
        assert service.registry._require_client()._registry_uri == mlflow_uri
        assert _mlflow_db_path(db_path).parent == tmp_path

        v1, record1, snap1, validation1 = _prepare_spec_candidate(
            service,
            artifacts,
            model_key=model_key,
            version="sim-202612-v1",
            rows=rows,
        )
        v2, _record2, _snap2, _validation2 = _prepare_spec_candidate(
            service,
            artifacts,
            model_key=model_key,
            version="sim-202612-v2",
            rows=rows,
        )
        release_v1 = _historical_release(
            service,
            monkeypatch,
            model_key=model_key,
            model_name=spec.model_name,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote validated v1",
            approval_id=f"approval-{model_key}-v1",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("mae within threshold",),
            fail_criteria=("mae regresses",),
            correlation_id=f"corr-{model_key}-v1",
        )

        repo = service.repository
        registry = service.registry
        assert isinstance(registry, MlflowRegistryAdapter)
        promoted_v1 = repo.get_model_version(spec.model_name, v1.version)
        assert promoted_v1 is not None
        expected_v1 = release_governance_values(promoted_v1)

        raw_v1 = registry._require_client().get_model_version(
            spec.model_name, str(registry._find_model_version(spec.model_name, v1.version).version)
        )
        _verify_registry_readback_against_source(
            repo,
            registry,
            raw_v1,
            model_key=model_key,
            version=v1.version,
            source=geographic_source,
            expected_snapshot_id=snap1.dataset_snapshot_id,
            expected_artifact_digest=record1.content_digest,
            expected_validation_run_id=validation1.validation_run_id,
            release=release_v1,
        )

        # Positive control: governed production alias resolves to v1.
        registry.assert_release_governance(
            model_name=spec.model_name,
            version=v1.version,
            expected=expected_v1,
            alias=ModelAlias.PRODUCTION,
        )

        # Negative 1: unpromoted v2 fails governance / wrong-version alias checks.
        with pytest.raises(MlflowAliasSynchronizationError, match="missing required release governance tags"):
            registry.assert_release_governance(
                model_name=spec.model_name,
                version=v2.version,
                expected=expected_v1,
                alias=ModelAlias.PRODUCTION,
            )

        # Shadow-promote v2 (still not PRODUCTION); asserting alias=PRODUCTION against v2 must fail.
        _historical_release(
            service,
            monkeypatch,
            model_key=model_key,
            model_name=spec.model_name,
            version=v2.version,
            release_type=ReleaseType.SHADOW,
            reason="shadow v2",
            approval_id=f"approval-{model_key}-v2-shadow",
            rollback_target=None,
            monitoring_window="24h",
            success_criteria=("shadow parity",),
            fail_criteria=("drift",),
            correlation_id=f"corr-{model_key}-v2-shadow",
        )
        shadow_v2 = repo.get_model_version(spec.model_name, v2.version)
        assert shadow_v2 is not None
        with pytest.raises(MlflowAliasSynchronizationError, match="does not resolve to the governed release version"):
            registry.assert_release_governance(
                model_name=spec.model_name,
                version=v2.version,
                expected=release_governance_values(shadow_v2),
                alias=ModelAlias.PRODUCTION,
            )

        _assert_disabled_model_rejects_new_releases(
            service,
            model_key=model_key,
            version=v2.version,
            rollback_target=v1.version,
        )

        # Negative 2: MLflow alias drifted to wrong version (v2) while durable points to v1.
        client = registry._require_client()
        raw_v2 = registry._find_model_version(spec.model_name, v2.version)
        assert raw_v2 is not None
        client.set_registered_model_alias(
            spec.model_name, ModelAlias.PRODUCTION.value, str(raw_v2.version)
        )
        remote_alias = registry.get_by_alias(model_name=spec.model_name, alias=ModelAlias.PRODUCTION)
        durable_alias = repo.get_alias(spec.model_name, ModelAlias.PRODUCTION)
        assert remote_alias is not None and durable_alias is not None
        assert remote_alias.version == v2.version
        assert durable_alias.version == v1.version

        with pytest.raises(MlflowAliasSynchronizationError, match="alias precondition mismatch"):
            registry.set_alias(
                model_name=spec.model_name, alias=ModelAlias.PRODUCTION, version=v2.version
            )
        with pytest.raises(MlflowAliasSynchronizationError, match="alias precondition mismatch"):
            registry.clear_alias(model_name=spec.model_name, alias=ModelAlias.PRODUCTION)

        # Negative 3: governance metadata mismatch & tampered artifact bytes fail closed.
        with pytest.raises(MlflowAliasSynchronizationError, match="disagree"):
            registry.assert_release_governance(
                model_name=spec.model_name,
                version=v1.version,
                expected={**expected_v1, "validation_run_id": "wrong-validation-run"},
            )
        artifacts._store.put(DurableArtifactStore._BLOBS, record1.content_digest, b"tampered-bytes")
        assert not artifacts.verify(record1.artifact_id)
    finally:
        engine.close()

    # Restart verification: drifted alias & durable state persisted inside tmp_path SQLite only.
    engine_reopened, service_reopened, _ = _build_durable(db_path)
    try:
        fresh_client = MlflowClient(tracking_uri=mlflow_uri, registry_uri=mlflow_uri)
        reopened_remote = service_reopened.registry._to_domain(
            fresh_client.get_model_version_by_alias(spec.model_name, ModelAlias.PRODUCTION.value)
        )
        reopened_durable = service_reopened.repository.get_alias(
            spec.model_name, ModelAlias.PRODUCTION
        )
        assert reopened_remote.version == v2.version
        assert reopened_durable is not None and reopened_durable.version == v1.version
        assert os.environ["MLFLOW_TRACKING_URI"] == "https://external-shared-mlflow.invalid"
        assert os.environ["MLFLOW_REGISTRY_URI"] == "https://external-shared-registry.invalid"
    finally:
        engine_reopened.close()
