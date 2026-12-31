from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tests.integration._model_publish_flag_fixture import enable_model_publish

pytest.importorskip(
    "lightgbm",
    reason="production model runtime verification requires LightGBM",
)
pytest.importorskip(
    "mlflow",
    reason="production model runtime verification requires MLflow",
)

from apps.api.app.routes.sitescore import (
    SiteScoreScoreJobPayload,
    create_sitescore_router,
)
from models.shared_ml import (
    MlflowProductionModelRuntime,
    ModelAlias,
    ModelBinding,
    ModelInferenceResult,
    ModelStage,
    ModelVersion,
    ProductionModelApprovalError,
    ProductionModelArtifactError,
    ProductionModelInputError,
    ProductionModelRegistryError,
    compute_content_digest,
    production_model_execution_required,
)
from models.shared_ml.oss_estimators import train_oss_estimator
from models.shared_ml.output_contracts import (
    HEATZONE_OUTPUT_TRANSFORM,
    SITESCORE_OUTPUT_TRANSFORM,
)
from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS
from modules.forecastops.application import RegisteredEstimatorForecastEngine
from modules.forecastops.domain import ForecastInput
from modules.heatzone.domain import HEATZONE_FEATURE_VERSION
from modules.heatzone.workers import run_heatzone_batch_score
from modules.learninghub.infrastructure import (
    InMemoryLearningHubRepository,
    MlflowRegistryAdapter,
)
from modules.sitescore.application.reporting import SiteScoreReportService
from modules.sitescore.domain import SITESCORE_FEATURE_VERSION, score_sites
from product_ops.modeling.contracts import MODEL_SPECS

# Keep the shared live fixture fresh while preserving one timestamp per run.
NOW = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
SITESCORE_MODEL_NAME = PRODUCTION_MODEL_CONTRACTS["sitescore"].model_name or ""


def _training_rows() -> list[dict[str, Any]]:
    return [
        {
            "tenant_id": f"tenant-{index % 2 + 1}",
            "target_format_code": "ODAY_G2",
            "h3_index": f"892630828{index % 5:01d}ffff",
            "latitude": 25.03 + index * 0.001,
            "longitude": 121.56 + index * 0.001,
            "geocode_confidence": 0.8 + (index % 5) * 0.03,
            "prior_90d_cell_net_revenue": float(300_000 + index * 18_000),
            "prior_90d_cell_transaction_count": 40 + index * 3,
            "prior_90d_cell_store_count": 1 + index % 4,
        }
        for index in range(20)
    ]


def _live_sitescore_row() -> dict[str, Any]:
    return {
        "candidate_site_id": "candidate-live-001",
        "tenant_id": "tenant-1",
        "target_format_code": "ODAY_G2",
        "h3_index": "8926308280fffff",
        "latitude": 25.033,
        "longitude": 121.565,
        "geocode_confidence": 0.98,
        "prior_90d_cell_net_revenue": 612_000.0,
        "prior_90d_cell_transaction_count": 92,
        "prior_90d_cell_store_count": 3,
        "heat_zone_score": 82.0,
        "monthly_rent": 52_000.0,
        "area_ping": 24.0,
        "comparable_store_count": 4,
        "source_snapshot_ids": ["poi-live-001", "listing-live-001"],
        "feature_snapshot_time": NOW.isoformat(),
        "view_version": SITESCORE_FEATURE_VERSION,
    }


def _registered_runtime(
    tmp_path: Path,
    *,
    stage: ModelStage = ModelStage.PRODUCTION,
    approved: bool = True,
    repository: Any | None = None,
    aliases: frozenset[ModelAlias] | None = None,
) -> tuple[MlflowProductionModelRuntime, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    rows = _training_rows()
    labels = [
        180_000.0
        + row["prior_90d_cell_net_revenue"] * 0.9
        + row["prior_90d_cell_transaction_count"] * 1_500.0
        - row["prior_90d_cell_store_count"] * 20_000.0
        for row in rows
    ]
    trained = train_oss_estimator(
        algorithm="lightgbm_regressor",
        feature_rows=rows,
        labels=labels,
        feature_names=MODEL_SPECS["sitescore"].feature_columns,
    )
    artifact_path = tmp_path / "sitescore-lightgbm.zip"
    artifact_bytes = trained.estimator.to_artifact_bytes()
    artifact_path.write_bytes(artifact_bytes)
    tracking_uri = f"sqlite:///{tmp_path / 'mlflow.db'}"
    mlflow_artifacts = tmp_path / "mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    from mlflow.tracking import MlflowClient

    client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
    experiment_name = "production-model-runtime-tests"
    if client.get_experiment_by_name(experiment_name) is None:
        client.create_experiment(
            experiment_name,
            artifact_location=mlflow_artifacts.as_uri(),
        )
    adapter = MlflowRegistryAdapter(
        repository if repository is not None else InMemoryLearningHubRepository(),
        tracking_uri=tracking_uri,
        experiment_name=experiment_name,
        client=client,
    )
    adapter.register_model_version(
        ModelVersion(
            model_name=SITESCORE_MODEL_NAME,
            version="2026.07.24",
            artifact_uri=artifact_path.as_uri(),
            dataset_snapshot_id="sitescore-training-live-20260724",
            feature_schema_version=SITESCORE_FEATURE_VERSION,
            label_version="sitescore-mature-revenue-v3",
            metrics={"mae": 9_000.0, "p80_coverage": 0.82},
            stage=stage,
            aliases=frozenset({ModelAlias.PRODUCTION}) if aliases is None else aliases,
            run_id="training-sitescore-20260724",
            git_sha="4d5e5e0",
            approved_by="model-risk-reviewer" if approved else None,
            approved_at=NOW if approved else None,
            monitoring_config={
                "artifact_sha256": compute_content_digest(artifact_bytes),
                "output_transform": dict(SITESCORE_OUTPUT_TRANSFORM),
            },
        )
    )
    return (
        MlflowProductionModelRuntime(
            tracking_uri=tracking_uri,
            client=client,
            # Explicitly declare the sitescore name mapping for this integration
            # test. Since sitescore is governed-disabled in production, the default
            # production_model_names() no longer includes it; the test exercises the
            # runtime directly with a real registered artifact.
            model_names={"sitescore": SITESCORE_MODEL_NAME},
        ),
        artifact_path,
    )


def _registered_governed_runtime(
    tmp_path: Path,
    repository: Any,
) -> tuple[MlflowProductionModelRuntime, Path]:
    """Actual artifact + actual release records, using only synthetic local data.

    Temporarily replaces ``MODEL_SPECS["sitescore"]`` with a
    ``production_release_enabled=True`` copy ONLY while creating the synthetic
    local release record inside ``service.request_release(...)``, and restores
    the canonical disabled contract automatically on return or exception. This
    never enables the governed-disabled service in production or represents
    real-label evidence or business approval. The injected registry must be the
    score worker's actual same-engine durable repository.
    """
    from models.shared_ml import MetricThreshold
    from modules.learninghub import LearningHubService, ReleaseType
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.governance import default_model_performance_drift_policy
    from shared.infrastructure.persistence import DurableArtifactStore, DurableAuditLog
    from tests.integration._learninghub_fixtures import model_card

    runtime, artifact = _registered_runtime(
        tmp_path,
        stage=ModelStage.DEV,
        approved=False,
        repository=repository,
        aliases=frozenset(),
    )
    adapter = MlflowRegistryAdapter(
        repository,
        tracking_uri=runtime.tracking_uri,
        experiment_name="production-model-runtime-tests",
        client=runtime.client,
    )
    service = LearningHubService(
        repository=repository,
        registry=adapter,
        audit_log=DurableAuditLog(
            repository._store.engine,
            worm_sink=LocalAppendOnlyWormSink(tmp_path / "synthetic-model-release-worm"),
        ),
        artifact_store=DurableArtifactStore(repository._store),
        runtime_mode="test",
    )
    enable_model_publish(service, tenant_id="tenant-a")
    model = repository.get_model_version(SITESCORE_MODEL_NAME, "2026.07.24")
    rows = _training_rows()
    # Training labels observe a full post-origin window and settle before the
    # training cutoff. Keep NOW for live inference freshness, not as its origin.
    training_origin = NOW - timedelta(days=91)
    training_feature_time = training_origin - timedelta(hours=1)
    label_maturity_time = training_origin + timedelta(days=90)
    service.register_dataset_snapshot(
        [
            {
                "view_name": "candidate_site_view",
                "view_version": SITESCORE_FEATURE_VERSION,
                "entity_id": f"synthetic-sitescore-training-{index}",
                "feature_snapshot_time": training_feature_time.isoformat(),
                "prediction_origin_time": training_origin.isoformat(),
                "source_snapshot_ids": [f"synthetic-sitescore-source-{index}"],
                "data_quality_score": 1.0,
                "confidence": 1.0,
                "features": row,
                "labels": {
                    "realized_90d_net_revenue": 180_000.0
                    + row["prior_90d_cell_net_revenue"] * 0.9
                    + row["prior_90d_cell_transaction_count"] * 1500.0
                    - row["prior_90d_cell_store_count"] * 20000.0
                },
                "label_maturity_time": label_maturity_time.isoformat(),
                "training_as_of_time": NOW.isoformat(),
            }
            for index, row in enumerate(rows)
        ],
        dataset_snapshot_id=model.dataset_snapshot_id,
    )
    policy = default_model_performance_drift_policy()
    metrics = {"normalized_mae": 0.11, "p80_coverage": 0.82}
    baseline = {"normalized_mae": 0.15, "p80_coverage": 0.78}
    thresholds = (
        MetricThreshold("normalized_mae", max_value=0.25),
        MetricThreshold("p80_coverage", min_value=0.70),
    )
    validation = service.validate_candidate(
        model_name=model.model_name,
        model_version=model.version,
        dataset_snapshot_id=model.dataset_snapshot_id,
        metrics=metrics,
        baseline_metrics=baseline,
        thresholds=thresholds,
        calibration_summary={"p80_coverage": 0.82},
        decision_policy=policy,
    )
    service.evaluate_backtest(
        model_name=model.model_name,
        model_version=model.version,
        dataset_snapshot_id=model.dataset_snapshot_id,
        code_version=model.git_sha,
        metrics=metrics,
        baseline_metrics=baseline,
        thresholds=thresholds,
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.82},
    )
    card = replace(
        model_card(
            model.version,
            model.dataset_snapshot_id,
            validation.validation_run_id,
            model_name=model.model_name,
        ),
        intended_use="Synthetic local SiteScore acceptance fixture",
        not_intended_use="Production scoring or business approval",
        feature_set_id="synthetic-sitescore-features",
        label_set_id="synthetic-sitescore-labels",
        algorithm="lightgbm_regressor",
        metrics_summary=metrics,
    )
    service.register_model_version(model_version=model, model_card=card, validation_run=validation)
    sitescore_spec = MODEL_SPECS["sitescore"]
    with patch.dict(
        MODEL_SPECS,
        {"sitescore": replace(sitescore_spec, production_release_enabled=True)},
    ):
        service.request_release(
            model_name=model.model_name,
            version=model.version,
            release_type=ReleaseType.FULL,
            reason="synthetic local acceptance fixture",
            approval_id="synthetic-local-approval",
            rollback_target=model.version,
            monitoring_window="48h",
            success_criteria=("local test inference succeeds",),
            fail_criteria=("local test regression",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="synthetic-local-release",
            expected_release_revision=repository.get_release_revision(model.model_name),
            idempotency_key="synthetic-local-governed-release",
        )
    return runtime, artifact


def test_real_lightgbm_artifact_reload_and_sitescore_inference(tmp_path: Path) -> None:
    runtime, _ = _registered_runtime(tmp_path)
    row = _live_sitescore_row()

    inference = runtime.infer(
        service="sitescore",
        rows=[row],
        expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
    )
    execution = SiteScoreReportService(
        model_runtime=runtime,
        require_production_model=True,
    ).score_candidates_with_execution([row], prediction_origin_time=NOW, scored_at=NOW)
    baseline = score_sites([row], prediction_origin_time=NOW, scored_at=NOW)[0]
    report = execution.reports[0]

    assert inference.engine == "lightgbm.LGBMRegressor"
    assert inference.binding.stage == ModelStage.PRODUCTION.value
    assert inference.binding.approved_by == "model-risk-reviewer"
    assert inference.binding.artifact_sha256
    assert inference.lower[0] <= inference.point[0] <= inference.upper[0]
    expected_monthly = max(0.0, inference.point[0]) * 30.4375 / 90.0
    assert report.m12.p50 == round(expected_monthly, 2)
    assert report.model_version == f"{SITESCORE_MODEL_NAME}:2026.07.24"
    assert report.m12.p50 != baseline.m12.p50


def test_production_sitescore_route_rejects_metadata_without_runtime() -> None:
    router = create_sitescore_router(
        model_binding=_binding("sitescore"),
        require_production_model=True,
    )
    endpoint = _route_endpoint(router, "/sitescore/score-jobs")

    with pytest.raises(HTTPException) as exc_info:
        endpoint(
            SiteScoreScoreJobPayload(features=[_live_sitescore_row()]),
            _request(),
            None,
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "SITESCORE_EXECUTION_CONTEXT_REQUIRED"


def test_production_sitescore_route_executes_registered_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _ = _registered_runtime(tmp_path)
    execution = SiteScoreReportService(
        model_runtime=runtime,
        require_production_model=True,
    ).score_candidates_with_execution(
        [_live_sitescore_row()],
        prediction_origin_time=NOW,
        scored_at=NOW,
    )
    payload = {
        "model_binding": execution.model_inference.to_audit_metadata(),
        "reports": [report.to_dict() for report in execution.reports],
    }
    assert payload["model_binding"]["model_engine"] == "lightgbm.LGBMRegressor"
    assert payload["model_binding"]["model_approved_by"] == "model-risk-reviewer"
    assert payload["reports"][0]["model_version"] == f"{SITESCORE_MODEL_NAME}:2026.07.24"

    # A working artifact does not give this generic endpoint the parent,
    # persisted request, leased job, and fenced worker publication authority.
    inline_calls = []

    def reject_inline(**kwargs):
        inline_calls.append(kwargs)
        pytest.fail("generic production route bypassed the execution request owner")

    monkeypatch.setattr(runtime, "infer", reject_inline)
    router = create_sitescore_router(model_runtime=runtime, require_production_model=True)
    with pytest.raises(HTTPException) as denied:
        _route_endpoint(router, "/sitescore/score-jobs")(
            SiteScoreScoreJobPayload(features=[_live_sitescore_row()]),
            _request(),
            None,
        )
    assert denied.value.status_code == 503
    assert denied.value.detail["code"] == "SITESCORE_EXECUTION_CONTEXT_REQUIRED"
    assert inline_calls == []


def test_production_runtime_fails_closed_without_registry_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    with pytest.raises(ProductionModelRegistryError, match="MLFLOW_TRACKING_URI"):
        MlflowProductionModelRuntime()


def test_live_data_requirement_cannot_be_downgraded_to_poc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    assert production_model_execution_required() is True


def test_production_runtime_rejects_unapproved_or_nonproduction_alias(
    tmp_path: Path,
) -> None:
    unapproved, _ = _registered_runtime(tmp_path / "unapproved", approved=False)
    with pytest.raises(ProductionModelApprovalError):
        unapproved.infer(
            service="sitescore",
            rows=[_live_sitescore_row()],
            expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
        )

    canary, _ = _registered_runtime(
        tmp_path / "canary",
        stage=ModelStage.CANARY,
    )
    with pytest.raises(ProductionModelApprovalError):
        canary.infer(
            service="sitescore",
            rows=[_live_sitescore_row()],
            expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
        )


def test_production_runtime_rejects_tampered_artifact(tmp_path: Path) -> None:
    runtime, artifact_path = _registered_runtime(tmp_path)
    artifact_path.write_bytes(b"tampered")

    with pytest.raises(ProductionModelArtifactError, match="digest"):
        runtime.infer(
            service="sitescore",
            rows=[_live_sitescore_row()],
            expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_snapshot_ids", []),
        ("feature_snapshot_time", None),
        ("view_version", "candidate-site-view-v0"),
        ("prior_90d_cell_net_revenue", None),
    ],
)
def test_production_runtime_rejects_incomplete_live_input_lineage(
    tmp_path: Path,
    field: str,
    value: Any,
) -> None:
    runtime, _ = _registered_runtime(tmp_path)
    row = {**_live_sitescore_row(), field: value}

    with pytest.raises(ProductionModelInputError):
        runtime.infer(
            service="sitescore",
            rows=[row],
            expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
        )


def test_heatzone_and_forecast_adapters_use_runtime_outputs() -> None:
    heatzone_runtime = _StubRuntime(points=(91.0,))
    heat_result = run_heatzone_batch_score(
        features=[
            {
                "h3_index": "h3-live-001",
                "tenant_id": "tenant-live-001",
                "h3_resolution": 9,
                "cell_latitude": 25.033,
                "cell_longitude": 121.565,
                "average_geocode_confidence": 0.98,
                "prior_opened_store_count": 1,
                "prior_28d_cell_net_revenue": 80_000.0,
                "prior_90d_cell_net_revenue": 250_000.0,
                "prior_28d_transaction_count": 12,
                "prior_90d_transaction_count": 40,
                "prior_90d_transaction_days": 24,
                "poi_count": 4,
                "source_snapshot_ids": ["poi-live"],
                "feature_snapshot_time": NOW.isoformat(),
                "view_version": HEATZONE_FEATURE_VERSION,
            }
        ],
        model_runtime=heatzone_runtime,
        require_production_model=True,
    )
    assert heat_result.scores[0].score == 50.0
    assert heat_result.scores[0].model_version == "heatzone:2026.07.24"

    forecast_runtime = _StubRuntime(points=(120_000.0, 130_000.0, 140_000.0, 150_000.0))
    engine = RegisteredEstimatorForecastEngine(forecast_runtime)
    result = engine.fit_predict(ForecastInput.from_mapping(_forecast_input()))
    assert result.bands[4].p50 == 120_000.0
    assert result.bands[24].p50 == 150_000.0
    assert result.model_version == "forecastops:2026.07.24"


def test_heatzone_production_adapter_rejects_legacy_v1_feature_rows() -> None:
    with pytest.raises(ValueError, match="v2 model input is missing"):
        run_heatzone_batch_score(
            features=[
                {
                    "h3_index": "h3-legacy-001",
                    "poi_count": 4,
                    "source_snapshot_ids": ["legacy-snapshot"],
                    "feature_snapshot_time": NOW.isoformat(),
                    "view_version": "geo-grid-view-v1",
                }
            ],
            model_runtime=_StubRuntime(points=(91.0,)),
            require_production_model=True,
        )


class _StubRuntime:
    def __init__(self, *, points: tuple[float, ...]) -> None:
        self.points = points

    def infer(
        self,
        *,
        service: str,
        rows: list[dict[str, Any]],
        expected_feature_schema_version: str,
    ) -> ModelInferenceResult:
        assert len(rows) == len(self.points)
        binding = _binding(service)
        return ModelInferenceResult(
            binding=binding,
            point=self.points,
            lower=tuple(value * 0.9 for value in self.points),
            upper=tuple(value * 1.1 for value in self.points),
            engine="lightgbm.LGBMRegressor",
            artifact_sha256="sha256:" + "a" * 64,
            model_metadata={
                "output_transform": dict(
                    HEATZONE_OUTPUT_TRANSFORM
                    if service == "heatzone"
                    else SITESCORE_OUTPUT_TRANSFORM
                    if service == "sitescore"
                    else {}
                )
            },
        )


def _binding(service: str) -> ModelBinding:
    return ModelBinding.from_model_version(
        service,
        ModelVersion(
            model_name=service,
            version="2026.07.24",
            artifact_uri=f"file:///models/{service}.zip",
            dataset_snapshot_id=f"{service}-training-live",
            feature_schema_version={
                "sitescore": SITESCORE_FEATURE_VERSION,
                "heatzone": HEATZONE_FEATURE_VERSION,
                "forecastops": "store-machine-timeseries-view-v1",
            }[service],
            label_version=f"{service}-label-v1",
            metrics={},
            stage=ModelStage.PRODUCTION,
            aliases=frozenset({ModelAlias.PRODUCTION}),
            run_id=f"{service}-run",
            git_sha="4d5e5e0",
            approved_by="reviewer",
            approved_at=NOW,
        ),
        artifact_sha256="sha256:" + "a" * 64,
        engine="lightgbm.LGBMRegressor",
        mlflow_run_id=f"mlflow-{service}-run",
    )


def _forecast_input() -> dict[str, Any]:
    start = NOW.date() - timedelta(days=28)
    return {
        "tenant_id": "tenant-live-001",
        "store_id": "store-live-001",
        "prediction_origin_time": NOW.isoformat(),
        "observations": [
            {
                "business_date": (start + timedelta(days=index)).isoformat(),
                "actual_revenue": 100_000 + index * 1_000,
                "machine_cycles": 20 + index,
                "data_quality_score": 0.95,
                "source_snapshot_ids": [f"pos-{index:02d}"],
            }
            for index in range(28)
        ],
    }


def _route_endpoint(router: Any, path: str) -> Any:
    return next(route.endpoint for route in router.routes if route.path == path)


def _request() -> Request:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/sitescore/score-jobs",
            "headers": [],
            "client": ("test", 123),
        }
    )
    request.state.correlation_id = "corr-production-runtime"
    return request


def _governed_sitescore_state(repository: Any, client: Any) -> dict[str, Any]:
    return {
        "versions": tuple(repository.list_model_versions(SITESCORE_MODEL_NAME)),
        "aliases": {
            alias: repository.get_alias(SITESCORE_MODEL_NAME, alias) for alias in ModelAlias
        },
        "revision": repository.get_release_revision(SITESCORE_MODEL_NAME),
        "sagas": tuple(repository.list_release_sagas(SITESCORE_MODEL_NAME)),
        "decisions": tuple(repository.list_release_decisions()),
        "remote_aliases": dict(client.get_registered_model(SITESCORE_MODEL_NAME).aliases),
        "remote_versions": tuple(
            sorted(
                (raw.version, raw.current_stage, dict(raw.tags), tuple(raw.aliases))
                for raw in client.search_model_versions(f"name='{SITESCORE_MODEL_NAME}'")
            )
        ),
    }


def _assert_sitescore_still_blocked(
    service: Any,
    repository: Any,
    client: Any,
    *,
    version: str,
    rollback_target: str | None,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS as CANONICAL_MODEL_SPECS
    from modules.learninghub import LearningHubError, ReleaseType

    reason = "SITESCORE_REAL_LABEL_EVIDENCE_AND_INDEPENDENT_APPROVAL_REQUIRED"
    assert MODEL_SPECS["sitescore"].production_release_enabled is False
    assert MODEL_SPECS["sitescore"].production_block_reason == reason
    assert CANONICAL_MODEL_SPECS["sitescore"].production_release_enabled is False
    assert CANONICAL_MODEL_SPECS["sitescore"].production_block_reason == reason

    before = _governed_sitescore_state(repository, client)
    for release_type in (ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL):
        with pytest.raises(LearningHubError, match=reason):
            service.request_release(
                model_name=SITESCORE_MODEL_NAME,
                version=version,
                release_type=release_type,
                reason=f"post-fixture blocked {release_type.value}",
                approval_id=f"post-fixture-approval-{release_type.value}",
                rollback_target=(
                    rollback_target
                    if release_type in {ReleaseType.CANARY, ReleaseType.FULL}
                    else None
                ),
                monitoring_window="48h",
                success_criteria=("blocked",),
                fail_criteria=("unexpected write",),
                requested_by="ml-owner",
                approved_by="reviewer-a",
                correlation_id=f"post-fixture-corr-{release_type.value}",
                expected_release_revision=repository.get_release_revision(SITESCORE_MODEL_NAME),
                idempotency_key=f"post-fixture-key-{version}-{release_type.value}",
            )
        assert _governed_sitescore_state(repository, client) == before


def test_registered_governed_runtime_restores_disabled_sitescore_contract_after_return(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mlflow.tracking import MlflowClient

    from models.shared_ml import MetricThreshold
    from modules.learninghub import LearningHubService
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.governance import default_model_performance_drift_policy
    from shared.infrastructure.persistence import (
        DurableArtifactStore,
        DurableAuditLog,
        DurableLearningHubRepository,
        SqliteDocumentStore,
        SqliteEngine,
    )
    from tests.integration._learninghub_fixtures import model_card

    external_uri = f"sqlite:///{tmp_path / 'external-registry.db'}"
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", external_uri)
    engine = SqliteEngine(str(tmp_path / "durable.db"))
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
        runtime, artifact = _registered_governed_runtime(tmp_path / "fixture", repository)
        adapter = MlflowRegistryAdapter(
            repository,
            tracking_uri=runtime.tracking_uri,
            experiment_name="production-model-runtime-tests",
            client=runtime.client,
        )
        service = LearningHubService(
            repository=repository,
            registry=adapter,
            audit_log=DurableAuditLog(
                engine,
                worm_sink=LocalAppendOnlyWormSink(tmp_path / "post-return-worm"),
            ),
            artifact_store=DurableArtifactStore(repository._store),
            runtime_mode="test",
        )
        enable_model_publish(service, tenant_id="tenant-a")

        # Register a second validated/backtested/approved candidate and verify
        # new SHADOW/CANARY/FULL releases remain blocked after fixture return.
        existing = repository.get_model_version(SITESCORE_MODEL_NAME, "2026.07.24")
        artifact_v2 = tmp_path / "fixture" / "sitescore-lightgbm-v2.zip"
        artifact_bytes = artifact.read_bytes()
        artifact_v2.write_bytes(artifact_bytes)
        candidate = ModelVersion(
            model_name=SITESCORE_MODEL_NAME,
            version="2026.07.25",
            artifact_uri=artifact_v2.as_uri(),
            dataset_snapshot_id=existing.dataset_snapshot_id,
            feature_schema_version=existing.feature_schema_version,
            label_version=existing.label_version,
            metrics=existing.metrics,
            stage=ModelStage.DEV,
            aliases=frozenset(),
            run_id="training-sitescore-20260725",
            git_sha=existing.git_sha,
            monitoring_config={
                "artifact_sha256": compute_content_digest(artifact_bytes),
                "output_transform": dict(SITESCORE_OUTPUT_TRANSFORM),
            },
        )
        adapter.register_model_version(candidate)
        policy = default_model_performance_drift_policy()
        metrics = {"normalized_mae": 0.11, "p80_coverage": 0.82}
        baseline = {"normalized_mae": 0.15, "p80_coverage": 0.78}
        thresholds = (
            MetricThreshold("normalized_mae", max_value=0.25),
            MetricThreshold("p80_coverage", min_value=0.70),
        )
        validation = service.validate_candidate(
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            metrics=metrics,
            baseline_metrics=baseline,
            thresholds=thresholds,
            calibration_summary={"p80_coverage": 0.82},
            decision_policy=policy,
        )
        service.evaluate_backtest(
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            metrics=metrics,
            baseline_metrics=baseline,
            thresholds=thresholds,
            decision_policy=policy,
            calibration_summary={"p80_coverage": 0.82},
        )
        card = replace(
            model_card(
                candidate.version,
                candidate.dataset_snapshot_id,
                validation.validation_run_id,
                model_name=candidate.model_name,
            ),
            intended_use="Synthetic local SiteScore acceptance fixture",
            not_intended_use="Production scoring or business approval",
            feature_set_id="synthetic-sitescore-features",
            label_set_id="synthetic-sitescore-labels",
            algorithm="lightgbm_regressor",
            metrics_summary=metrics,
        )
        service.register_model_version(
            model_version=candidate,
            model_card=card,
            validation_run=validation,
        )
        _assert_sitescore_still_blocked(
            service,
            repository,
            runtime.client,
            version="2026.07.25",
            rollback_target="2026.07.24",
        )
        external_client = MlflowClient(tracking_uri=external_uri, registry_uri=external_uri)
        assert external_client.search_registered_models() == []
    finally:
        engine.close()


def test_registered_governed_runtime_restores_disabled_sitescore_contract_after_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mlflow.tracking import MlflowClient

    from modules.learninghub import LearningHubService
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.infrastructure.persistence import (
        DurableArtifactStore,
        DurableAuditLog,
        DurableLearningHubRepository,
        SqliteDocumentStore,
        SqliteEngine,
    )

    engine = SqliteEngine(str(tmp_path / "durable-failed.db"))
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
        fixture_dir = tmp_path / "failed-fixture"
        with monkeypatch.context() as failing:

            def fail_release(self, **kwargs):
                assert MODEL_SPECS["sitescore"].production_release_enabled is True
                raise RuntimeError("injected mid-release failure")

            failing.setattr(LearningHubService, "request_release", fail_release)
            with pytest.raises(RuntimeError, match="injected mid-release failure"):
                _registered_governed_runtime(fixture_dir, repository)

        tracking_uri = f"sqlite:///{fixture_dir / 'mlflow.db'}"
        client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
        adapter = MlflowRegistryAdapter(
            repository,
            tracking_uri=tracking_uri,
            experiment_name="production-model-runtime-tests",
            client=client,
        )
        service = LearningHubService(
            repository=repository,
            registry=adapter,
            audit_log=DurableAuditLog(
                engine,
                worm_sink=LocalAppendOnlyWormSink(tmp_path / "post-exception-worm"),
            ),
            artifact_store=DurableArtifactStore(repository._store),
            runtime_mode="test",
        )
        enable_model_publish(service, tenant_id="tenant-a")
        state = _governed_sitescore_state(repository, client)
        assert state["sagas"] == ()
        assert state["decisions"] == ()
        assert state["remote_aliases"] == {}
        assert all(alias is None for alias in state["aliases"].values())
        _assert_sitescore_still_blocked(
            service,
            repository,
            client,
            version="2026.07.24",
            rollback_target="2026.07.24",
        )
    finally:
        engine.close()
