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

import pytest
from mlflow.tracking import MlflowClient

from apps.data_platform.identifiers import store_id_for_place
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
    artifact_uri,
    build_model_registry_evidence,
    compute_content_digest,
)
from modules.learninghub import (
    LearningHubService,
    MlflowRegistryAdapter,
    ReleaseType,
    run_learninghub_release,
)
from modules.learninghub.domain.dataset_snapshot import (
    PointInTimeViolation,
    build_dataset_snapshot,
)
from modules.learninghub.infrastructure.mlflow_adapter import (
    MlflowAliasSynchronizationError,
    release_governance_values,
)
from product_ops.modeling.contracts import MODEL_SPECS, DataBounds
from product_ops.modeling.install_views import ModelReadyViewInstaller
from product_ops.modeling.release import prepare_model_rows
from product_ops.modeling.storage import ModelReadyDataError, PostgresModelReadySource
from shared.governance import default_model_performance_drift_policy
from shared.infrastructure.persistence import (
    DurableArtifactStore,
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from tests.integration._model_publish_flag_fixture import enable_model_publish
from tests.integration.test_model_ready_geo_views import (
    H3_INDEX,
    ORIGIN,
    _install_minimal_authoritative_schema,
    _PsycopgInstallationClient,
    _seed_point_in_time_history,
)
from tests.integration.test_seed_snapshot_compatibility import (
    build_sitescore_360_opening_bundle,
)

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


@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_real_geo_rows_diagnose_dataset_snapshot_maturity_blocker(
    intake_blank_db, db_path: str, monkeypatch: pytest.MonkeyPatch, model_key: str,
) -> None:
    """A diagnostic, NOT evidence that geographic model registration succeeds.

    Unlike the legacy registry-only fixtures below, these rows come from the
    installed production SQL and pass the actual prepare_model_rows entrypoint.
    The shared DatasetSnapshot gate currently rejects their 90/28-day labels:
    only Forecast's horizon_weeks is admitted there. Do not move maturity back
    to feature time or add a fabricated horizon to make this test register.
    Fixing that gate requires scope outside this task's five owned files.
    """
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://external-shared-mlflow.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://external-shared-registry.invalid")
    spec = MODEL_SPECS[model_key]
    start = datetime.combine(ORIGIN, datetime.min.time(), tzinfo=UTC)
    bounds = DataBounds(start=start, end=start + timedelta(days=1), max_rows=100)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_a, target_a, _tenant_c, _target_c, _runs = _seed_point_in_time_history(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)
        loaded = replace(source.load(spec, bounds), as_of_time=datetime(2026, 1, 1, tzinfo=UTC))
        prepared = prepare_model_rows(spec, loaded)

        # This small causal fixture has three tenants, not 360 training rows.
        assert len(loaded.rows) == len(prepared) == 3
        if model_key == "sitescore":
            identities = connection.execute(
                "SELECT tenant_id, store_id FROM core.stores WHERE opened_on = %s",
                (ORIGIN,),
            ).fetchall()
            expected_keys = {f"{tenant}:{store}:{start.isoformat()}" for tenant, store in identities}
            assert f"{tenant_a}:{target_a}:{start.isoformat()}" in expected_keys
        else:
            identities = connection.execute(
                "SELECT DISTINCT s.tenant_id, g.h3_res_9 FROM core.stores s "
                "JOIN data_plane.place_geography g ON (g.tenant_id, g.store_id) = (s.tenant_id, s.store_id) "
                "WHERE s.opened_on < %s AND g.valid_from < %s",
                (ORIGIN, start),
            ).fetchall()
            expected_keys = {
                f"{tenant}:{cell}:{ORIGIN.isoformat()}:{start.isoformat()}"
                for tenant, cell in identities
            }
            assert f"{tenant_a}:{H3_INDEX}:{ORIGIN.isoformat()}:{start.isoformat()}" in expected_keys
        assert {row.mapping["entity_id"] for row in prepared} == expected_keys
        query_lineage = f"postgres:{spec.relation}:sha256:{loaded.query_sha256}"
        for row in prepared:
            mapping = row.mapping
            assert mapping["features"]["tenant_id"]
            assert query_lineage in mapping["source_snapshot_ids"]
            assert len(mapping["source_snapshot_ids"]) > 1
            assert mapping["feature_snapshot_time"] < mapping["prediction_origin_time"]
            assert mapping["prediction_origin_time"] < mapping["label_maturity_time"] <= loaded.as_of_time
            assert "horizon_weeks" not in mapping["features"]

        # The formal preparation path already rejects the old future-origin fixture.
        future = dict(loaded.rows[0], prediction_origin_time=loaded.as_of_time + timedelta(hours=1))
        with pytest.raises(ModelReadyDataError, match="must not exceed training as_of_time"):
            prepare_model_rows(spec, replace(loaded, rows=(future,)))

    engine, service, _artifacts = _build_durable(db_path)
    try:
        with pytest.raises(PointInTimeViolation, match="label_maturity_time must not be after feature_snapshot_time"):
            service.register_dataset_snapshot([row.mapping for row in prepared])
        assert not service.repository.list_model_versions(spec.model_name)
        assert not service.registry._require_client().search_registered_models()
    finally:
        engine.close()


def _sitescore_model_ready_rows(
    model_key: str,
    *,
    schedule,
    opening_snapshot_id,
    dataset_version: str,
    config_sha256: str,
    as_of: datetime,
) -> list[dict[str, object]]:
    spec = MODEL_SPECS[model_key]
    snapshot_iso = as_of.isoformat()
    origin_iso = (as_of + timedelta(hours=1)).isoformat()
    source_ids = [
        str(opening_snapshot_id),
        f"dataset_version:{dataset_version}",
        f"config_sha256:{config_sha256}",
    ]
    return [
        {
            "view_name": spec.relation,
            "view_version": spec.expected_view_version,
            "entity_id": str(store_uuid),
            "feature_snapshot_time": snapshot_iso,
            "prediction_origin_time": origin_iso,
            "source_snapshot_ids": source_ids,
            "data_quality_score": 0.99,
            "confidence": 0.96,
            "labels": {spec.label_column: 250_000 + idx * 1_000},
            "label_maturity_time": snapshot_iso,
            "features": {
                "event_time": snapshot_iso,
                "opened_on": opened.isoformat(),
                "source_store_id": place_id,
                "prior_90d_cell_store_count": 3,
            },
        }
        for idx, (place_id, store_uuid, opened) in enumerate(schedule, start=1)
    ]


def _prepare_spec_candidate(
    service: LearningHubService,
    artifact_store: DurableArtifactStore,
    *,
    model_key: str,
    version: str,
    rows: list[dict[str, object]],
) -> tuple[ModelVersion, object, object]:
    spec = MODEL_SPECS[model_key]
    snapshot = service.register_dataset_snapshot(rows, dataset_snapshot_id=None)
    policy = default_model_performance_drift_policy()
    metrics = {"normalized_mae": 0.14, "p80_coverage": 0.80}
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
                segment_value="standard",
                metrics={"normalized_mae": 0.14},
                record_count=spec.minimum_segment_rows,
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
        training_period="2025-12-20/2026-07-15",
        validation_period="2026-07-16/2026-10-14",
        algorithm=spec.algorithm,
        baseline="temporal_training_mean",
        metrics_summary=metrics,
        segment_metrics=(
            {"segment_name": spec.segment_column, "segment_value": "standard", "normalized_mae": 0.14},
        ),
        calibration_summary={"p80_coverage": 0.80},
        explainability_method="model-native-feature-attribution",
        limitations=("SIMULATED 360-store local verification only",),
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
    return registered, record, snapshot


def _verify_registry_readback_against_source(
    repo: DurableLearningHubRepository,
    registry: MlflowRegistryAdapter,
    raw,
    *,
    model_key: str,
    version: str,
    bundle,
    expected_artifact_digest: str,
):
    spec = MODEL_SPECS[model_key]
    expected_rows = _sitescore_model_ready_rows(
        model_key,
        schedule=bundle.schedule,
        opening_snapshot_id=bundle.snapshot_v2,
        dataset_version=bundle.sitescore_spec.dataset_version,
        config_sha256=bundle.sitescore_spec.config_sha256(),
        as_of=bundle.sitescore_spec.as_of,
    )
    expected_snapshot = build_dataset_snapshot(expected_rows)
    expected_store_ids = {row["store_id"] for row in bundle.expected_sitescore_inventory}
    expected_source_ids = set(expected_snapshot.source_snapshot_ids)

    durable = repo.get_model_version(spec.model_name, version)
    remote = registry._to_domain(raw)
    card = repo.get_model_card(spec.model_name, version)
    if durable is None or card is None:
        raise ValueError(f"missing durable model version or card for {spec.model_name}:{version}")
    validation = repo.get_validation_run(card.validation_run_id)
    if validation is None or not validation.passed:
        raise ValueError(f"missing passed validation run for {spec.model_name}:{version}")

    persisted_dataset = repo.get_dataset_snapshot(durable.dataset_snapshot_id)
    if persisted_dataset is None:
        raise ValueError(
            f"missing dataset snapshot {durable.dataset_snapshot_id} for {spec.model_name}:{version}"
        )

    actual_store_ids = {record.entity_id for record in persisted_dataset.records}
    if actual_store_ids != expected_store_ids:
        missing = sorted(expected_store_ids - actual_store_ids)
        unexpected = sorted(actual_store_ids - expected_store_ids)
        raise ValueError(
            f"store inventory mismatch for {spec.model_name}:{version}: "
            f"missing={missing[:3]} unexpected={unexpected[:3]}"
        )

    actual_source_ids = set(persisted_dataset.source_snapshot_ids)
    if actual_source_ids != expected_source_ids:
        raise ValueError(
            f"source snapshot/version mismatch for {spec.model_name}:{version}: "
            f"{sorted(actual_source_ids)} != {sorted(expected_source_ids)}"
        )

    observed_dataset_ids = {
        "durable": durable.dataset_snapshot_id,
        "remote": remote.dataset_snapshot_id,
        "mlflow_tag": raw.tags.get(registry._tag("dataset_snapshot_id")),
        "model_card": card.dataset_snapshot_id,
        "validation": validation.dataset_snapshot_id,
    }
    if any(value != expected_snapshot.dataset_snapshot_id for value in observed_dataset_ids.values()):
        raise ValueError(
            f"dataset_snapshot_id mismatch for {spec.model_name}:{version}: "
            f"{observed_dataset_ids} != {expected_snapshot.dataset_snapshot_id}"
        )

    if persisted_dataset.view_versions != {spec.relation: spec.expected_view_version}:
        raise ValueError(f"unexpected view versions: {persisted_dataset.view_versions}")
    if raw.tags.get(registry._tag("artifact_sha256")) != expected_artifact_digest:
        raise ValueError("artifact_sha256 tag mismatch")
    return durable, remote, card, validation, persisted_dataset


@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_sitescore_and_heatzone_dual_registry_readback_survives_restart(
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
    bundle = build_sitescore_360_opening_bundle()
    rows = _sitescore_model_ready_rows(
        model_key,
        schedule=bundle.schedule,
        opening_snapshot_id=bundle.snapshot_v2,
        dataset_version=bundle.sitescore_spec.dataset_version,
        config_sha256=bundle.sitescore_spec.config_sha256(),
        as_of=bundle.sitescore_spec.as_of,
    )

    engine1, service1, artifacts1 = _build_durable(db_path)
    try:
        registry1 = service1.registry
        assert isinstance(registry1, MlflowRegistryAdapter)
        assert registry1.tracking_uri == mlflow_uri
        assert registry1._require_client().tracking_uri == mlflow_uri
        assert registry1._require_client()._registry_uri == mlflow_uri

        registered, record, dataset_snapshot = _prepare_spec_candidate(
            service1,
            artifacts1,
            model_key=model_key,
            version=version,
            rows=rows,
        )
        assert registered.stage is ModelStage.DEV
        assert not registered.aliases
        assert dataset_snapshot.entity_count == 360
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
                bundle=bundle,
                expected_artifact_digest=record.content_digest,
            )
        )
        assert persisted_dataset.entity_count == 360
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


@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_sitescore_and_heatzone_readback_catches_wrong_store_same_count_and_wrong_source_version(
    db_path: str,
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://external-shared-mlflow.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://external-shared-registry.invalid")
    mlflow_uri = _mlflow_sqlite_uri(db_path)

    spec = MODEL_SPECS[model_key]
    bundle = build_sitescore_360_opening_bundle()
    expected_store_ids = {row["store_id"] for row in bundle.expected_sitescore_inventory}

    wrong_store_place = f"{bundle.sitescore_spec.merchant_source_id}-STORE-999"
    wrong_store_schedule = [
        *bundle.schedule[:-1],
        (wrong_store_place, store_id_for_place(wrong_store_place), bundle.schedule[-1][2]),
    ]
    assert len(wrong_store_schedule) == 360

    engine1, service1, artifacts1 = _build_durable(db_path)
    try:
        wrong_store_rows = _sitescore_model_ready_rows(
            model_key,
            schedule=wrong_store_schedule,
            opening_snapshot_id=bundle.snapshot_v2,
            dataset_version=bundle.sitescore_spec.dataset_version,
            config_sha256=bundle.sitescore_spec.config_sha256(),
            as_of=bundle.sitescore_spec.as_of,
        )
        _, rec_wrong_store, _ = _prepare_spec_candidate(
            service1,
            artifacts1,
            model_key=model_key,
            version="sim-202612-wrong-store",
            rows=wrong_store_rows,
        )

        wrong_version_rows = _sitescore_model_ready_rows(
            model_key,
            schedule=bundle.schedule,
            opening_snapshot_id=bundle.snapshot_v1,
            dataset_version="sim-wrong-v999",
            config_sha256=bundle.sitescore_spec.config_sha256(),
            as_of=bundle.sitescore_spec.as_of,
        )
        _, rec_wrong_version, _ = _prepare_spec_candidate(
            service1,
            artifacts1,
            model_key=model_key,
            version="sim-202612-wrong-version",
            rows=wrong_version_rows,
        )
    finally:
        engine1.close()

    engine2, service2, _ = _build_durable(db_path)
    try:
        repo = service2.repository
        registry = service2.registry
        assert isinstance(registry, MlflowRegistryAdapter)
        fresh_client = MlflowClient(tracking_uri=mlflow_uri, registry_uri=mlflow_uri)

        # Negative A: Same 360 count, wrong store -> durable & remote match each other yet fail source check.
        raw_wrong_store = fresh_client.get_model_version(
            spec.model_name,
            str(registry._find_model_version(spec.model_name, "sim-202612-wrong-store").version),
        )
        durable_ws = repo.get_model_version(spec.model_name, "sim-202612-wrong-store")
        remote_ws = registry._to_domain(raw_wrong_store)
        assert durable_ws is not None
        assert durable_ws.dataset_snapshot_id == remote_ws.dataset_snapshot_id
        assert repo.get_dataset_snapshot(durable_ws.dataset_snapshot_id).entity_count == 360
        with pytest.raises(ValueError, match="store inventory mismatch"):
            _verify_registry_readback_against_source(
                repo,
                registry,
                raw_wrong_store,
                model_key=model_key,
                version="sim-202612-wrong-store",
                bundle=bundle,
                expected_artifact_digest=rec_wrong_store.content_digest,
            )

        # Negative B: Both ends point to wrong source/data version despite matching 360 stores.
        raw_wrong_version = fresh_client.get_model_version(
            spec.model_name,
            str(registry._find_model_version(spec.model_name, "sim-202612-wrong-version").version),
        )
        durable_wv = repo.get_model_version(spec.model_name, "sim-202612-wrong-version")
        remote_wv = registry._to_domain(raw_wrong_version)
        assert durable_wv is not None
        assert durable_wv.dataset_snapshot_id == remote_wv.dataset_snapshot_id
        persisted_wv = repo.get_dataset_snapshot(durable_wv.dataset_snapshot_id)
        assert persisted_wv is not None
        assert {r.entity_id for r in persisted_wv.records} == expected_store_ids
        with pytest.raises(ValueError, match="source snapshot/version mismatch"):
            _verify_registry_readback_against_source(
                repo,
                registry,
                raw_wrong_version,
                model_key=model_key,
                version="sim-202612-wrong-version",
                bundle=bundle,
                expected_artifact_digest=rec_wrong_version.content_digest,
            )
    finally:
        engine2.close()


@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
def test_alias_pointing_to_wrong_version_and_governance_drift_fail_closed(
    db_path: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://external-shared-mlflow.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://external-shared-registry.invalid")
    mlflow_uri = _mlflow_sqlite_uri(db_path)

    spec = MODEL_SPECS[model_key]
    bundle = build_sitescore_360_opening_bundle()
    v1_rows = _sitescore_model_ready_rows(
        model_key,
        schedule=bundle.schedule,
        opening_snapshot_id=bundle.snapshot_v2,
        dataset_version=bundle.sitescore_spec.dataset_version,
        config_sha256=bundle.sitescore_spec.config_sha256(),
        as_of=bundle.sitescore_spec.as_of,
    )
    v2_rows = _sitescore_model_ready_rows(
        model_key,
        schedule=bundle.schedule,
        opening_snapshot_id=bundle.snapshot_v2,
        dataset_version=bundle.sitescore_spec.dataset_version,
        config_sha256=bundle.sitescore_spec.config_sha256(),
        as_of=bundle.sitescore_spec.as_of + timedelta(days=1),
    )

    engine, service, artifacts = _build_durable(db_path)
    enable_model_publish(service, tenant_id="tenant-modeling")
    try:
        assert isinstance(service.registry, MlflowRegistryAdapter)
        assert service.registry.tracking_uri == mlflow_uri
        assert service.registry._require_client().tracking_uri == mlflow_uri
        assert service.registry._require_client()._registry_uri == mlflow_uri
        assert _mlflow_db_path(db_path).parent == tmp_path

        v1, record1, _snap1 = _prepare_spec_candidate(
            service,
            artifacts,
            model_key=model_key,
            version="sim-202612-v1",
            rows=v1_rows,
        )
        v2, _record2, _snap2 = _prepare_spec_candidate(
            service,
            artifacts,
            model_key=model_key,
            version="sim-202612-v2",
            rows=v2_rows,
        )
        _release(
            service,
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
            bundle=bundle,
            expected_artifact_digest=record1.content_digest,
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
        _release(
            service,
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
