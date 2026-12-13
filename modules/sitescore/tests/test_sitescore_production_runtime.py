from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from models.shared_ml.output_contracts import (
    SITESCORE_OUTPUT_TRANSFORM,
    ModelOutputContractError,
)
from models.shared_ml.production_runtime import ModelInferenceResult
from models.shared_ml.registry import ModelAlias, ModelStage, ModelVersion
from models.shared_ml.scoring_binding import ModelBinding
from modules.sitescore import (
    InMemorySiteScoreRepository,
    SiteScoreRuntimeConfigurationError,
)
from modules.sitescore.application.reporting import SiteScoreReportService
from modules.sitescore.domain.scoring import (
    SITESCORE_FEATURE_VERSION,
    SiteScoreFeatureInput,
    SiteScoreFeatureInputError,
    score_site,
    to_sitescore_model_row,
)
from modules.sitescore.workers.scoring_worker import SiteScoreScoringWorker
from shared.infrastructure.persistence import (
    DurableSiteScoreRepository,
    SqliteDocumentStore,
    SqliteEngine,
)

# 生產端以牆鐘檢查 feature snapshot 不得超過 SITESCORE_FEATURE_MAX_AGE（90 天），
# 固定日期會在 90 天後讓整批測試變紅，所以改成相對牆鐘的時間點。
NOW = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)


class RecordingRuntime:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        model = ModelVersion(
            model_name="sitescore",
            version="approved-2026.07.24",
            artifact_uri="gs://oday-models/sitescore/model.zip",
            dataset_snapshot_id="training-live-001",
            feature_schema_version=SITESCORE_FEATURE_VERSION,
            label_version="mature-revenue-v3",
            metrics={"mae": 8200.0},
            stage=ModelStage.PRODUCTION,
            aliases=frozenset({ModelAlias.PRODUCTION}),
            run_id="mlflow-run-sitescore-001",
            git_sha="abc1234",
            approved_by="model-review-board",
            approved_at=NOW,
        )
        self.binding = ModelBinding.from_model_version(
            "sitescore",
            model,
            artifact_sha256="sha256:" + ("a" * 64),
            engine="lightgbm.LGBMRegressor",
            mlflow_run_id="mlflow-run-sitescore-001",
        )

    def infer(self, **kwargs: Any) -> ModelInferenceResult:
        self.calls.append(kwargs)
        count = len(kwargs["rows"])
        return ModelInferenceResult(
            binding=self.binding,
            point=(315_000.0,) * count,
            lower=(270_000.0,) * count,
            upper=(360_000.0,) * count,
            engine="lightgbm.LGBMRegressor",
            artifact_sha256="sha256:" + ("a" * 64),
            model_metadata={
                "output_transform": dict(SITESCORE_OUTPUT_TRANSFORM),
            },
        )


def _feature() -> dict[str, Any]:
    return {
        "candidate_site_id": "candidate-live-001",
        "tenant_id": "tenant-live-001",
        "target_format_code": "ODAY_G2",
        "h3_index": "8926308280fffff",
        "latitude": 25.033964,
        "longitude": 121.564468,
        "geocode_confidence": 0.98,
        "prior_90d_cell_net_revenue": 1_800_000.0,
        "prior_90d_cell_transaction_count": 720,
        "prior_90d_cell_store_count": 4,
        "heat_zone_score": 84.0,
        "monthly_rent": 52_000.0,
        "area_ping": 24.0,
        "comparable_store_count": 5,
        "feature_snapshot_time": NOW.isoformat(),
        "view_version": SITESCORE_FEATURE_VERSION,
        "source_snapshot_ids": ["listing-live-001", "poi-live-001"],
    }


def _repository(path: Path) -> tuple[SqliteEngine, DurableSiteScoreRepository]:
    engine = SqliteEngine(path)
    return engine, DurableSiteScoreRepository(SqliteDocumentStore(engine))


def test_production_worker_invokes_model_runtime_and_survives_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "sitescore.sqlite3"
    engine, repository = _repository(database)
    runtime = RecordingRuntime()
    try:
        result = SiteScoreScoringWorker(
            repository=repository,
            model_runtime=runtime,
            runtime_mode="production",
        ).run(features=[_feature()], prediction_origin_time=NOW)
        report_id = result.reports[0].report_id
        assert result.reports[0].m12.p50 == 106_531.25
        assert result.reports[0].payback_period is None
        assert result.reports[0].payback_p50_months is None
        assert "financial_inputs_unavailable" in result.reports[0].warnings
        assert result.reports[0].recommendation.value != "GO"
        assert result.reports[0].model_version == "sitescore:approved-2026.07.24"
        assert runtime.calls[0]["service"] == "sitescore"
        assert set(runtime.calls[0]["rows"][0]) >= {
            "tenant_id",
            "target_format_code",
            "h3_index",
            "prior_90d_cell_net_revenue",
            "prior_90d_cell_transaction_count",
            "prior_90d_cell_store_count",
            "source_snapshot_ids",
        }
    finally:
        engine.close()

    reopened_engine, reopened = _repository(database)
    try:
        restored = reopened.get_report(report_id)
        assert restored is not None
        assert restored.m12.p50 == 106_531.25
        assert restored.payback_period is None
        assert restored.payback_p50_months is None
        summary = reopened.get_sitescore_run(restored.sitescore_run_id)
        assert summary is not None and summary.payback_p50_months is None
        assert restored.to_dict()["payback_period"] is None
        assert restored.to_summary_dict()["paybackPeriod"] is None
        assert reopened.latest("candidate-live-001") == restored
    finally:
        reopened_engine.close()


def test_production_rejects_missing_memory_or_model_bindings(tmp_path: Path) -> None:
    with pytest.raises(
        SiteScoreRuntimeConfigurationError,
        match="injected durable repository",
    ):
        SiteScoreReportService(runtime_mode="production")
    with pytest.raises(
        SiteScoreRuntimeConfigurationError,
        match="injected durable repository",
    ):
        SiteScoreReportService(
            repository=InMemorySiteScoreRepository(),
            runtime_mode="production",
        )

    engine, repository = _repository(tmp_path / "sitescore.sqlite3")
    try:
        service = SiteScoreReportService(
            repository=repository,
            runtime_mode="production",
        )
        with pytest.raises(RuntimeError, match="runtime was not composed"):
            service.score_candidates([_feature()])
    finally:
        engine.close()


def test_production_adapter_rejects_legacy_v1_feature_rows(tmp_path: Path) -> None:
    engine, repository = _repository(tmp_path / "sitescore.sqlite3")
    try:
        legacy = {
            "candidate_site_id": "candidate-legacy-001",
            "heat_zone_score": 84.0,
            "monthly_rent": 52_000.0,
            "area_ping": 24.0,
            "feature_snapshot_time": NOW.isoformat(),
            "view_version": "candidate-site-view-v1",
            "source_snapshot_ids": ["legacy-snapshot"],
        }
        with pytest.raises(ValueError, match="v2 model input is missing"):
            SiteScoreReportService(
                repository=repository,
                model_runtime=RecordingRuntime(),
                runtime_mode="production",
            ).score_candidates([legacy])
    finally:
        engine.close()


def test_production_flag_cannot_enable_fixed_scorecard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from modules.sitescore.application import reporting

    monkeypatch.setattr(
        reporting,
        "score_sites",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("fixed SiteScore baseline was invoked")
        ),
    )
    engine, repository = _repository(tmp_path / "sitescore.sqlite3")
    try:
        runtime = RecordingRuntime()
        reports = SiteScoreReportService(
            repository=repository,
            model_runtime=runtime,
            require_production_model=False,
            runtime_mode="production",
        ).score_candidates([_feature()])
        assert reports[0].m12.p50 == 106_531.25
        assert len(runtime.calls) == 1
    finally:
        engine.close()


def test_baseline_scoring_survives_absent_feature_snapshot_time() -> None:
    """The optional point-in-time field must not break the baseline path.

    ``feature_snapshot_time`` is optional so the production boundary can reject
    rows without a real snapshot. The deterministic baseline (used by listing
    promotion) still has to produce a serializable report, flagged with an
    explicit warning instead of a fabricated snapshot.
    """

    report = score_site(
        SiteScoreFeatureInput(
            candidate_site_id="candidate-baseline-001",
            heat_zone_score=84.0,
            monthly_rent=52_000.0,
            area_ping=24.0,
            comparable_store_count=5,
        ),
        prediction_origin_time=NOW,
    )
    assert report.feature_snapshot_time == NOW
    assert "missing_feature_snapshot_time" in report.warnings
    assert report.to_dict()["feature_snapshot_time"] == NOW.isoformat()
    assert report.to_summary_dict()["featureSnapshotTime"] == NOW.isoformat()


def test_baseline_scoring_normalizes_naive_feature_snapshot_time() -> None:
    report = score_site(
        SiteScoreFeatureInput(
            candidate_site_id="candidate-baseline-002",
            feature_snapshot_time=NOW.replace(tzinfo=None),
            heat_zone_score=84.0,
            comparable_store_count=5,
        ),
        prediction_origin_time=NOW,
    )
    assert report.feature_snapshot_time == NOW
    assert "missing_feature_snapshot_time" not in report.warnings


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [(25.033964, 0.0), (0.0, 121.564468), (0.0, 0.0)],
)
def test_production_model_row_rejects_half_geocoded_location(
    latitude: float,
    longitude: float,
) -> None:
    feature = _feature() | {"latitude": latitude, "longitude": longitude}
    with pytest.raises(ValueError, match=r"location\(latitude/longitude\)"):
        to_sitescore_model_row(feature)


@pytest.mark.parametrize("field", ["prior_90d_cell_transaction_count", "prior_90d_cell_store_count"])
@pytest.mark.parametrize(
    ("observed", "expected"),
    [(0, 0), (2, 2), (2.0, 2), ("3", 3), (Decimal("2.00000000000000000"), 2),
     (Decimal("9007199254740993.0"), 9007199254740993), (Decimal("0.0"), 0)],
)
@pytest.mark.parametrize("typed", [False, True], ids=["mapping", "typed"])
def test_model_row_preserves_exact_legacy_counts(field, observed, expected, typed) -> None:
    # Typed rows mirror retained candidates, whose adapters keep stored types.
    feature = (
        replace(SiteScoreFeatureInput.from_mapping(_feature()), **{field: observed})
        if typed else _feature() | {field: observed}
    )
    row = to_sitescore_model_row(feature)
    assert row[field] == expected
    assert type(row[field]) is int


@pytest.mark.parametrize(
    "counts", [("720", 4), (720, 0.0), (720.0, "0")], ids=["string_tx", "float_zero", "float_tx_string_zero"],
)
def test_production_scores_typed_exact_legacy_counts(counts) -> None:
    feature = replace(
        SiteScoreFeatureInput.from_mapping(_feature()),
        prior_90d_cell_transaction_count=counts[0],
        prior_90d_cell_store_count=counts[1],
    )
    runtime = RecordingRuntime()
    repository = InMemorySiteScoreRepository()
    service = SiteScoreReportService(
        repository=repository, model_runtime=runtime, require_production_model=True,
    )
    service.score_candidates([feature], prediction_origin_time=NOW)
    row, = runtime.calls[0]["rows"]
    observed = (row["prior_90d_cell_transaction_count"], row["prior_90d_cell_store_count"])
    assert observed == (720, int(float(counts[1])))
    assert all(type(value) is int for value in observed)
    assert len(repository.history("candidate-live-001")) == 1


@pytest.mark.parametrize("field", ["prior_90d_cell_transaction_count", "prior_90d_cell_store_count"])
@pytest.mark.parametrize(
    "observed",
    [-1, -0.5, 0.5, True, False, "1.5", "2.0",
     Decimal("720.00000000000001"), Decimal("1.00000000000000001"), Decimal("1e-400")],
)
@pytest.mark.parametrize("typed", [False, True], ids=["mapping", "typed"])
def test_production_rejects_invalid_counts_before_inference(field, observed, typed) -> None:
    feature = (
        replace(SiteScoreFeatureInput.from_mapping(_feature()), **{field: observed})
        if typed else _feature() | {field: observed}
    )
    runtime = RecordingRuntime()
    repository = InMemorySiteScoreRepository()
    service = SiteScoreReportService(
        repository=repository, model_runtime=runtime, require_production_model=True,
    )
    with pytest.raises(SiteScoreFeatureInputError) as error:
        service.score_candidates([feature], prediction_origin_time=NOW)
    assert error.value.code == SiteScoreFeatureInputError.INVALID_FEATURES
    assert field in str(error.value)
    assert runtime.calls == []
    assert repository.history("candidate-live-001") == []


def test_production_report_rejects_features_observed_after_prediction_origin() -> None:
    runtime = RecordingRuntime()
    service = SiteScoreReportService(
        repository=InMemorySiteScoreRepository(),
        model_runtime=runtime,
        require_production_model=True,
    )
    with pytest.raises(ValueError, match="after the prediction origin"):
        service.score_candidates([_feature()], prediction_origin_time=NOW - timedelta(seconds=1))

    assert runtime.calls == []


class _MetadataRuntime(RecordingRuntime):
    """Runtime whose inference result carries a broken ``model_metadata``."""

    def __init__(self, metadata: Any) -> None:
        super().__init__()
        self._metadata = metadata

    def infer(self, **kwargs: Any) -> ModelInferenceResult:
        self.calls.append(kwargs)
        count = len(kwargs["rows"])
        return ModelInferenceResult(
            binding=self.binding,
            point=(315_000.0,) * count,
            lower=(270_000.0,) * count,
            upper=(360_000.0,) * count,
            engine="lightgbm.LGBMRegressor",
            artifact_sha256="sha256:" + ("a" * 64),
            model_metadata=self._metadata,
        )


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, "type NoneType"),
        ("output_transform=90d", "type str"),
        ([("output_transform", {})], "type list"),
        ({}, "declared no output_transform"),
        ({"feature_schema_version": SITESCORE_FEATURE_VERSION}, "declared no output"),
    ],
)
def test_production_scoring_fails_closed_on_unusable_model_metadata(
    tmp_path: Path,
    metadata: Any,
    expected: str,
) -> None:
    """M6: a runtime with no usable ``model_metadata`` must not score.

    The regression this guards is silent degradation, not a crash: the previous
    code passed ``output_transform=None`` onwards, which surfaced as a generic
    "output transform is missing" contract error and hid the fact that the
    registered model returned no metadata to check at all.
    """

    engine, repository = _repository(tmp_path / "sitescore-metadata.sqlite3")
    runtime = _MetadataRuntime(metadata)
    try:
        service = SiteScoreReportService(
            repository=repository,
            model_runtime=runtime,
            runtime_mode="production",
        )
        with pytest.raises(ModelOutputContractError, match=expected):
            service.score_candidates([_feature()])
        # Fail closed means fail *before* persistence.
        assert repository.history("candidate-live-001") == []
        assert repository.latest("candidate-live-001") is None
    finally:
        engine.close()


def test_production_scoring_accepts_declared_output_transform(tmp_path: Path) -> None:
    """Control for the test above: a conforming transform still scores."""

    engine, repository = _repository(tmp_path / "sitescore-metadata-ok.sqlite3")
    runtime = _MetadataRuntime({"output_transform": dict(SITESCORE_OUTPUT_TRANSFORM)})
    try:
        reports = SiteScoreReportService(
            repository=repository,
            model_runtime=runtime,
            runtime_mode="production",
        ).score_candidates([_feature()], prediction_origin_time=NOW)
        assert reports[0].m12.p50 == 106_531.25
    finally:
        engine.close()


def test_production_model_scoring_fails_closed_on_missing_quality(tmp_path: Path) -> None:
    engine, repository = _repository(tmp_path / "sitescore-quality.sqlite3")
    runtime = RecordingRuntime()
    try:
        feature_missing = _feature()  # _feature() has no average_confidence or data_quality_score
        reports = SiteScoreReportService(
            repository=repository,
            model_runtime=runtime,
            runtime_mode="production",
        ).score_candidates([feature_missing], prediction_origin_time=NOW)
        assert reports[0].confidence == 0.0
        assert reports[0].recommendation.value == "INVESTIGATE"
        assert "missing_source_confidence" in reports[0].warnings
        assert "missing_data_quality_score" in reports[0].warnings
        assert "missing_source_confidence" in reports[0].key_negative_factors
        assert "missing_data_quality_score" in reports[0].key_negative_factors

        # Measured feature produces complete confidence
        feature_measured = _feature() | {
            "average_confidence": 0.95,
            "data_quality_score": 0.90,
        }
        measured_reports = SiteScoreReportService(
            repository=repository,
            model_runtime=runtime,
            runtime_mode="production",
        ).score_candidates([feature_measured], prediction_origin_time=NOW)
        assert measured_reports[0].confidence == pytest.approx(0.855, abs=0.001)
        assert "missing_source_confidence" not in measured_reports[0].warnings
        assert "missing_data_quality_score" not in measured_reports[0].warnings
    finally:
        engine.close()
