from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

pytest.importorskip(
    "lightgbm",
    reason="ForecastOps train-to-runtime verification requires LightGBM",
)
pytest.importorskip(
    "mlflow",
    reason="ForecastOps train-to-runtime verification requires MLflow",
)

from models.model_ready.storage import PostgresModelReadySource
from models.shared_ml import (
    InMemoryArtifactStore,
    MlflowProductionModelRuntime,
    ModelAlias,
    ModelStage,
    ProductionModelInputError,
)
from modules.forecastops.application import RegisteredEstimatorForecastEngine
from modules.forecastops.domain import (
    FORECASTOPS_FEATURE_SCHEMA_ID,
    FORECASTOPS_MODEL_FEATURES,
    ForecastInput,
    StoreDayObservation,
)
from modules.forecastops.model_contract import FORECASTOPS_LABEL_NAME
from modules.learninghub import LearningHubService
from modules.learninghub.infrastructure import (
    InMemoryLearningHubRepository,
    MlflowRegistryAdapter,
)
from pipelines.features import FeaturePipelineRunner
from pipelines.training import TrainingPipelineRunner
from product_ops.modeling.contracts import MODEL_SPECS, DataBounds
from product_ops.modeling.forecast_training import (
    HISTORICAL_CORRECTION_EXCLUSION_REASON,
    ForecastHorizonContractError,
    HistoricalCorrectionPolicy,
    expand_forecast_horizon_rows,
    expand_forecast_horizon_samples,
)
from product_ops.modeling.release import prepare_model_rows
from product_ops.modeling.storage import LoadedModelReadyRows, ModelReadyDataError

NOW = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)


def test_forecast_training_artifact_loads_and_scores_through_runtime(
    tmp_path: Path,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    service = LearningHubService()
    artifacts = InMemoryArtifactStore()
    snapshot = service.register_dataset_snapshot(
        _forecast_training_records(),
        dataset_snapshot_id="forecast-training-view-live-20260724",
    )
    feature_artifact = FeaturePipelineRunner(
        repository=service.repository,
        artifact_store=artifacts,
    ).run(
        model_name=spec.model_name,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        feature_schema_version=spec.feature_schema_version,
        feature_set_id=spec.feature_set_id,
        actor="forecast-training-test",
    )
    training = TrainingPipelineRunner(
        service=service,
        artifact_store=artifacts,
    ).run(
        model_name=spec.model_name,
        model_version="2026.07.24-contract",
        feature_artifact=feature_artifact,
        label_name=spec.label_name,
        feature_schema_version=spec.feature_schema_version,
        label_version=spec.label_version,
        thresholds=(),
        segment_field=spec.segment_column,
        algorithm=spec.algorithm,
        actor="forecast-training-test",
        run_id="forecast-training-runtime-contract",
        git_sha="c72804b8",
    )

    artifact_bytes = artifacts.open_artifact(training.model_artifact.artifact_id)
    assert artifact_bytes is not None
    loaded = TrainingPipelineRunner(
        service=service,
        artifact_store=artifacts,
    ).load_model_artifact(training.model_artifact)

    assert spec.feature_schema_version == FORECASTOPS_FEATURE_SCHEMA_ID
    assert spec.feature_columns == FORECASTOPS_MODEL_FEATURES
    assert feature_artifact.feature_names == FORECASTOPS_MODEL_FEATURES
    assert loaded.encoder.feature_names == FORECASTOPS_MODEL_FEATURES
    assert (
        training.model_artifact.metadata["feature_schema_version"] == FORECASTOPS_FEATURE_SCHEMA_ID
    )
    assert training.model_version.feature_schema_version == FORECASTOPS_FEATURE_SCHEMA_ID

    artifact_path = tmp_path / "forecast-lightgbm.zip"
    artifact_path.write_bytes(artifact_bytes)
    tracking_uri = f"sqlite:///{tmp_path / 'mlflow.db'}"
    registry = MlflowRegistryAdapter(
        InMemoryLearningHubRepository(),
        tracking_uri=tracking_uri,
        experiment_name="forecast-train-runtime-contract",
    )
    registry.register_model_version(
        training.model_version._replace(
            artifact_uri=artifact_path.as_uri(),
            stage=ModelStage.PRODUCTION,
            aliases=frozenset({ModelAlias.PRODUCTION}),
            approved_by="independent-model-reviewer",
            approved_at=NOW,
            monitoring_config={
                "artifact_sha256": training.model_artifact.content_digest,
            },
        )
    )

    engine = RegisteredEstimatorForecastEngine(
        MlflowProductionModelRuntime(tracking_uri=tracking_uri)
    )
    result = engine.fit_predict(_live_forecast_input())

    assert set(result.bands) == {4, 8, 12, 24}
    horizon_p50 = [result.bands[horizon].p50 for horizon in (4, 8, 12, 24)]
    assert len(set(horizon_p50)) == 4
    assert horizon_p50 == sorted(horizon_p50)
    assert result.model_name == spec.model_name
    assert result.model_version == f"{spec.model_name}:2026.07.24-contract"
    assert result.metadata["feature_schema_version"] == FORECASTOPS_FEATURE_SCHEMA_ID
    assert engine.last_inference is not None
    assert engine.last_inference.binding.feature_schema_version == (FORECASTOPS_FEATURE_SCHEMA_ID)
    for band in result.bands.values():
        assert 0 <= band.p10 <= band.p50 <= band.p90


def test_forecast_runtime_fails_closed_before_inference_without_live_contract() -> None:
    engine = RegisteredEstimatorForecastEngine(_UnexpectedRuntime())

    with pytest.raises(ProductionModelInputError, match="requires tenant_id"):
        engine.fit_predict(_live_forecast_input(tenant_id=None))
    with pytest.raises(ProductionModelInputError, match="at least 28 days"):
        engine.fit_predict(_live_forecast_input(days=27))


def test_forecast_runtime_rejects_future_stale_and_gapped_history() -> None:
    engine = RegisteredEstimatorForecastEngine(_UnexpectedRuntime())
    valid = _live_forecast_input()

    future = replace(
        valid,
        observations=(
            *valid.observations,
            replace(
                valid.observations[-1],
                business_date=valid.prediction_origin_time.date(),
            ),
        ),
    )
    with pytest.raises(
        ProductionModelInputError,
        match="on or after prediction origin",
    ):
        engine.fit_predict(future)

    stale = replace(
        valid,
        prediction_origin_time=valid.prediction_origin_time + timedelta(days=1),
    )
    with pytest.raises(ProductionModelInputError, match=r"\(stale\)"):
        engine.fit_predict(stale)

    missing_date = valid.prediction_origin_time.date() - timedelta(days=7)
    gapped = replace(
        valid,
        observations=tuple(
            observation
            for observation in valid.observations
            if observation.business_date != missing_date
        ),
    )
    with pytest.raises(ProductionModelInputError, match="contiguous daily history"):
        engine.fit_predict(gapped)


def test_forecast_daily_rows_expand_to_semantic_horizon_average_labels() -> None:
    raw_rows = _forecast_daily_rows(days=180)

    expanded = expand_forecast_horizon_rows(raw_rows)
    origin = date(2026, 1, 1)
    origin_rows = {int(row["horizon_weeks"]): row for row in expanded if row["date"] == origin}

    assert set(origin_rows) == {4, 8, 12, 24}
    for horizon_weeks, row in origin_rows.items():
        horizon_days = horizon_weeks * 7
        expected = sum(70_000.0 + index * 1_000.0 for index in range(horizon_days)) / horizon_days
        assert row["daily_net_revenue"] == pytest.approx(expected)
        assert row["horizon_weeks"] == horizon_weeks
        assert row["feature_snapshot_time"] == raw_rows[0]["feature_snapshot_time"]
        assert row["prediction_origin_time"] == raw_rows[0]["prediction_origin_time"]
        assert row["label_maturity_time"] == raw_rows[horizon_days - 1]["label_maturity_time"]
        assert row["prediction_origin_time"] < row["label_maturity_time"]
    labels = [float(origin_rows[horizon]["daily_net_revenue"]) for horizon in (4, 8, 12, 24)]
    assert labels == sorted(labels)
    assert len(set(labels)) == 4


@pytest.mark.parametrize(
    ("horizon_weeks", "horizon_days", "expected_horizons"),
    [
        (4, 28, {4}),
        (8, 56, {4, 8}),
        (12, 84, {4, 8, 12}),
        (24, 168, {4, 8, 12, 24}),
    ],
)
def test_forecast_horizon_expansion_verifies_exact_windows_and_source_unions(
    horizon_weeks: int,
    horizon_days: int,
    expected_horizons: set[int],
) -> None:
    raw_rows = _forecast_daily_rows(days=horizon_days)
    expanded = expand_forecast_horizon_rows(raw_rows)
    origin = date(2026, 1, 1)
    origin_rows = {int(row["horizon_weeks"]): row for row in expanded if row["date"] == origin}

    assert set(origin_rows) == expected_horizons
    target_row = origin_rows[horizon_weeks]
    expected_mean = sum(70_000.0 + i * 1_000.0 for i in range(horizon_days)) / horizon_days
    assert target_row["daily_net_revenue"] == pytest.approx(expected_mean)
    assert target_row["entity_id"] == f"tenant-live-001:store-live-001:2026-01-01:w{horizon_weeks}"
    assert target_row["label_maturity_time"] == raw_rows[horizon_days - 1]["label_maturity_time"]
    assert target_row["source_snapshot_ids"] == sorted(
        f"orders-live-run-{i:03d}" for i in range(horizon_days)
    )


def test_forecast_horizon_expansion_preserves_valid_string_multi_and_uuid_sources() -> None:
    uuid_source = UUID("12345678-1234-5678-1234-567812345678")
    raw_rows = _forecast_daily_rows(days=168)
    raw_rows[0]["source_snapshot_ids"] = "  orders-live-run-000  "
    raw_rows[1]["source_snapshot_ids"] = uuid_source
    raw_rows[-1]["source_snapshot_ids"] = [
        "orders-live-run-167",
        "orders-live-run-167-extra",
    ]

    expanded = expand_forecast_horizon_rows(raw_rows)
    w24_row = next(row for row in expanded if row["horizon_weeks"] == 24)
    expected_sources = sorted(
        {
            "orders-live-run-000",
            str(uuid_source),
            *(f"orders-live-run-{i:03d}" for i in range(2, 167)),
            "orders-live-run-167",
            "orders-live-run-167-extra",
        }
    )
    assert w24_row["source_snapshot_ids"] == expected_sources


@pytest.mark.parametrize(
    "bad_source",
    [
        [None],
        [],
        None,
        "",
        "   ",
        [""],
        ["   "],
        ["orders-live-run-167", None],
        ["orders-live-run-167", ""],
        [123],
        [False],
        123,
        b"orders-live-run-167",
        {"source": "orders-live-run-167"},
    ],
)
def test_forecast_horizon_rejects_null_empty_or_non_string_last_day_source_at_168_days(
    bad_source: object,
) -> None:
    raw_rows = _forecast_daily_rows(days=168)
    raw_rows[-1]["source_snapshot_ids"] = bad_source

    with pytest.raises(ForecastHorizonContractError, match="source snapshot lineage"):
        expand_forecast_horizon_rows(raw_rows)


@pytest.mark.parametrize("horizon_days", [28, 56, 84, 168])
@pytest.mark.parametrize("bad_source", [[None], []])
def test_forecast_horizon_rejects_null_or_empty_last_day_source_across_all_horizons(
    horizon_days: int,
    bad_source: list[object],
) -> None:
    raw_rows = _forecast_daily_rows(days=horizon_days)
    raw_rows[-1]["source_snapshot_ids"] = bad_source

    with pytest.raises(ForecastHorizonContractError, match="source snapshot lineage"):
        expand_forecast_horizon_rows(raw_rows)


def test_forecast_horizon_handles_last_day_shortfalls_and_internal_date_gaps() -> None:
    with pytest.raises(ForecastHorizonContractError, match="complete canonical horizon window"):
        expand_forecast_horizon_rows(_forecast_daily_rows(days=27))

    for shortfall_days, expected_horizons in (
        (55, {4}),
        (83, {4, 8}),
        (167, {4, 8, 12}),
    ):
        expanded = expand_forecast_horizon_rows(_forecast_daily_rows(days=shortfall_days))
        day0_horizons = {
            int(row["horizon_weeks"]) for row in expanded if row["date"] == date(2026, 1, 1)
        }
        assert day0_horizons == expected_horizons

    gapped_28 = _forecast_daily_rows(days=29)
    del gapped_28[26]
    assert len(gapped_28) == 28
    with pytest.raises(ForecastHorizonContractError, match="complete canonical horizon window"):
        expand_forecast_horizon_rows(gapped_28)

    for target_horizon_weeks, horizon_days, expected_day0_horizons in (
        (8, 56, {4}),
        (12, 84, {4, 8}),
        (24, 168, {4, 8, 12}),
    ):
        gapped = _forecast_daily_rows(days=horizon_days + 1)
        missing_date = gapped[horizon_days - 2]["date"]
        assert isinstance(missing_date, date)
        del gapped[horizon_days - 2]
        assert len(gapped) == horizon_days

        expanded_gapped = expand_forecast_horizon_rows(gapped)
        day0_gapped = {
            int(row["horizon_weeks"])
            for row in expanded_gapped
            if row["date"] == date(2026, 1, 1)
        }
        assert day0_gapped == expected_day0_horizons
        assert target_horizon_weeks not in day0_gapped
        assert all(int(row["horizon_weeks"]) != target_horizon_weeks for row in expanded_gapped)
        assert all(
            row["date"] + timedelta(days=int(row["horizon_weeks"]) * 7 - 1) < missing_date
            for row in expanded_gapped
        )


def test_forecast_horizon_rejects_future_features_and_immature_horizon_labels() -> None:
    equal_times = _forecast_daily_rows(days=28)
    equal_times[0]["feature_snapshot_time"] = equal_times[0]["prediction_origin_time"]
    with pytest.raises(
        ForecastHorizonContractError,
        match="feature_snapshot_time must precede prediction_origin_time",
    ):
        expand_forecast_horizon_rows(equal_times)

    future_features = _forecast_daily_rows(days=28)
    future_features[0]["feature_snapshot_time"] = (
        future_features[0]["prediction_origin_time"] + timedelta(seconds=1)  # type: ignore[operator]
    )
    with pytest.raises(
        ForecastHorizonContractError,
        match="feature_snapshot_time must precede prediction_origin_time",
    ):
        expand_forecast_horizon_rows(future_features)

    premature_labels = _forecast_daily_rows(days=28)
    origin_time = premature_labels[0]["prediction_origin_time"]
    for row in premature_labels:
        row["label_maturity_time"] = origin_time - timedelta(seconds=1)  # type: ignore[operator]
    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot precede prediction origin",
    ):
        expand_forecast_horizon_rows(premature_labels)


def test_forecast_horizon_mid_series_historical_correction_excludes_affected_origins_and_keeps_healthy() -> None:
    corrected_store = _forecast_daily_rows(
        days=210,
        tenant_id="tenant-live-001",
        store_id="store-corrected",
        source_prefix="corr",
    )
    healthy_store = _forecast_daily_rows(
        days=210,
        tenant_id="tenant-live-001",
        store_id="store-healthy",
        source_prefix="healthy",
    )
    # Simulate a mid-series historical order correction on day 60 at T_corr.
    # Only day 60's label_maturity_time and the 29 origins (days 60..88) whose
    # 28-day prior feature window contains day 60 advance to T_corr.
    t_corr = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    corrected_store[60]["label_maturity_time"] = t_corr
    for idx in range(60, 89):
        corrected_store[idx]["feature_snapshot_time"] = t_corr
        corrected_store[idx]["prediction_origin_time"] = t_corr + timedelta(microseconds=1)
    combined = [*corrected_store, *healthy_store]

    result = expand_forecast_horizon_samples(combined)
    assert result.policy is HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
    assert len(result.excluded_samples) > 0
    affected_dates = {
        corrected_store[idx]["date"] for idx in range(60, 89)
    }
    assert all(s.store_id == "store-corrected" for s in result.excluded_samples)
    assert all(s.origin_date in affected_dates for s in result.excluded_samples)
    assert all(
        s.reason == HISTORICAL_CORRECTION_EXCLUSION_REASON
        for s in result.excluded_samples
    )
    # Every admitted sample strictly obeys PIT maturity and preserves healthy origins.
    assert all(
        row["feature_snapshot_time"] < row["prediction_origin_time"] <= row["label_maturity_time"]
        for row in result.rows
    )
    admitted_corrected_dates = {
        row["date"] for row in result.rows if row["store_id"] == "store-corrected"
    }
    assert corrected_store[59]["date"] in admitted_corrected_dates
    assert corrected_store[89]["date"] in admitted_corrected_dates
    assert all(row["date"] not in affected_dates for row in result.rows if row["store_id"] == "store-corrected")
    admitted_healthy = [row for row in result.rows if row["store_id"] == "store-healthy"]
    expected_healthy = expand_forecast_horizon_rows(healthy_store)
    assert len(admitted_healthy) == len(expected_healthy)

    # Summary exposes affected entities and explicit exclusion counts.
    summary = result.summary()
    assert summary["policy"] == HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS.value
    assert summary["excluded_count"] == len(result.excluded_samples)
    assert summary["affected_stores"] == ["store-corrected"]
    assert summary["exclusion_reason_counts"] == {
        HISTORICAL_CORRECTION_EXCLUSION_REASON: len(result.excluded_samples)
    }

    # FAIL_BATCH policy refuses the batch explicitly.
    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot precede prediction origin",
    ):
        expand_forecast_horizon_samples(
            combined,
            historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
        )

    # A genuinely premature label (before calendar horizon end) still fails closed.
    premature = _forecast_daily_rows(days=210, store_id="store-premature")
    premature_time = datetime.combine(premature[5]["date"], datetime.min.time(), tzinfo=UTC)
    premature[0]["feature_snapshot_time"] = premature_time
    premature[0]["prediction_origin_time"] = premature_time + timedelta(microseconds=1)
    for idx in range(28):
        premature[idx]["label_maturity_time"] = premature_time - timedelta(seconds=1)
    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot precede prediction origin",
    ):
        expand_forecast_horizon_samples([*premature, *healthy_store])

    # prepare_model_rows inherits the single policy and still enforces as_of_time maturity.
    spec = MODEL_SPECS["forecastops"]
    max_maturity = max(row["label_maturity_time"] for row in result.rows)
    loaded = LoadedModelReadyRows(
        rows=tuple(combined),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 10, 1, tzinfo=UTC),
            10_000,
        ),
        query_sha256="c" * 64,
        as_of_time=max_maturity,
    )
    prepared = prepare_model_rows(spec, loaded)
    assert len(prepared) == len(result.rows)
    with pytest.raises(ModelReadyDataError, match="label is not mature at training as_of_time"):
        prepare_model_rows(spec, replace(loaded, as_of_time=max_maturity - timedelta(seconds=1)))


def test_forecast_horizon_enforces_tenant_and_store_isolation() -> None:
    alpha_shared = _forecast_daily_rows(
        days=168,
        tenant_id="tenant-alpha",
        store_id="store-shared",
        source_prefix="alpha-shared",
        base_revenue=70_000.0,
    )
    beta_shared = _forecast_daily_rows(
        days=28,
        tenant_id="tenant-beta",
        store_id="store-shared",
        source_prefix="beta-shared",
        base_revenue=200_000.0,
    )
    alpha_other = _forecast_daily_rows(
        days=56,
        tenant_id="tenant-alpha",
        store_id="store-other",
        source_prefix="alpha-other",
        base_revenue=300_000.0,
    )

    expanded = expand_forecast_horizon_rows([*alpha_shared, *beta_shared, *alpha_other])

    by_group: dict[tuple[str, str], dict[int, dict[str, object]]] = {}
    for row in expanded:
        key = (str(row["tenant_id"]), str(row["store_id"]))
        if row["date"] == date(2026, 1, 1):
            by_group.setdefault(key, {})[int(row["horizon_weeks"])] = row

    assert set(by_group[("tenant-alpha", "store-shared")]) == {4, 8, 12, 24}
    assert set(by_group[("tenant-beta", "store-shared")]) == {4}
    assert set(by_group[("tenant-alpha", "store-other")]) == {4, 8}

    beta_w4 = by_group[("tenant-beta", "store-shared")][4]
    assert beta_w4["daily_net_revenue"] == pytest.approx(
        sum(200_000.0 + i * 1_000.0 for i in range(28)) / 28
    )
    assert beta_w4["source_snapshot_ids"] == sorted(f"beta-shared-{i:03d}" for i in range(28))

    alpha_other_w8 = by_group[("tenant-alpha", "store-other")][8]
    assert alpha_other_w8["daily_net_revenue"] == pytest.approx(
        sum(300_000.0 + i * 1_000.0 for i in range(56)) / 56
    )
    assert alpha_other_w8["source_snapshot_ids"] == sorted(
        f"alpha-other-{i:03d}" for i in range(56)
    )

    alpha_shared_w24 = by_group[("tenant-alpha", "store-shared")][24]
    assert alpha_shared_w24["source_snapshot_ids"] == sorted(
        f"alpha-shared-{i:03d}" for i in range(168)
    )

    for missing_field in ("tenant_id", "store_id"):
        invalid = _forecast_daily_rows(days=28)
        invalid[0][missing_field] = "   "
        with pytest.raises(ForecastHorizonContractError, match="tenant_id and store_id"):
            expand_forecast_horizon_rows(invalid)


def test_prepare_model_rows_enforces_forecast_source_and_temporal_contracts() -> None:
    spec = MODEL_SPECS["forecastops"]
    raw_rows = _forecast_daily_rows(days=168)
    as_of_time = raw_rows[167]["label_maturity_time"]
    assert isinstance(as_of_time, datetime)

    def _loaded_rows(rows: list[dict[str, object]], *, as_of: datetime) -> LoadedModelReadyRows:
        return LoadedModelReadyRows(
            rows=tuple(rows),
            relation=spec.relation,
            bounds=DataBounds(
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 7, 1, tzinfo=UTC),
                1_000,
            ),
            query_sha256="b" * 64,
            as_of_time=as_of,
        )

    prepared = prepare_model_rows(spec, _loaded_rows(raw_rows, as_of=as_of_time))
    w24 = next(
        row.mapping for row in prepared if row.mapping["features"]["horizon_weeks"] == 24
    )
    lineage_id = f"postgres:{spec.relation}:sha256:{'b' * 64}"
    expected_mean = sum(70_000.0 + i * 1_000.0 for i in range(168)) / 168
    assert w24["labels"][spec.label_name] == pytest.approx(expected_mean)
    assert w24["source_snapshot_ids"] == sorted(
        [lineage_id, *(f"orders-live-run-{i:03d}" for i in range(168))]
    )
    assert w24["feature_snapshot_time"] < w24["prediction_origin_time"]
    assert w24["prediction_origin_time"] < w24["label_maturity_time"]
    assert w24["label_maturity_time"] == as_of_time
    assert w24["label_maturity_time"] <= w24["training_as_of_time"]

    for bad_source in ([None], [], ["orders-live-run-167", None]):
        bad_rows = _forecast_daily_rows(days=168)
        bad_rows[-1]["source_snapshot_ids"] = bad_source
        with pytest.raises(
            ModelReadyDataError,
            match="forecastops: forecast horizon labels require source snapshot lineage",
        ):
            prepare_model_rows(spec, _loaded_rows(bad_rows, as_of=as_of_time))

    future_rows = _forecast_daily_rows(days=168)
    future_rows[0]["feature_snapshot_time"] = future_rows[0]["prediction_origin_time"]
    with pytest.raises(
        ModelReadyDataError,
        match="feature_snapshot_time must precede prediction_origin_time",
    ):
        prepare_model_rows(spec, _loaded_rows(future_rows, as_of=as_of_time))

    with pytest.raises(ModelReadyDataError, match="label is not mature at training as_of_time"):
        prepare_model_rows(
            spec,
            _loaded_rows(raw_rows, as_of=as_of_time - timedelta(seconds=1)),
        )


def test_forecast_horizon_rejects_duplicate_dates_and_ineligible_rows() -> None:
    duplicate_rows = _forecast_daily_rows(days=28)
    duplicate_rows.append(dict(duplicate_rows[0]))
    with pytest.raises(ForecastHorizonContractError, match="duplicate dates"):
        expand_forecast_horizon_rows(duplicate_rows)

    ineligible_rows = _forecast_daily_rows(days=28)
    ineligible_rows[10]["is_training_eligible"] = False
    with pytest.raises(ForecastHorizonContractError, match="training eligible"):
        expand_forecast_horizon_rows(ineligible_rows)


def test_forecast_horizon_accepts_zero_net_revenue_and_rejects_non_finite_values() -> None:
    zero_rows = _forecast_daily_rows(days=168)
    for row in zero_rows:
        row["daily_net_revenue"] = 0.0
    expanded = expand_forecast_horizon_rows(zero_rows)
    w24_row = next(row for row in expanded if row["horizon_weeks"] == 24)
    assert w24_row["daily_net_revenue"] == 0.0

    for bad_revenue in (None, True, "not-a-number", float("nan"), float("inf")):
        bad_rows = _forecast_daily_rows(days=28)
        bad_rows[0]["daily_net_revenue"] = bad_revenue
        with pytest.raises(ForecastHorizonContractError, match="must be finite"):
            expand_forecast_horizon_rows(bad_rows)


def test_postgres_model_ready_source_load_rejects_wrong_view_name_version_and_ineligible_rows() -> None:
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
        10,
    )

    class _StubClient:
        def __init__(self, row_overrides: dict[str, object]) -> None:
            self.row_overrides = row_overrides

        def query_one(self, sql: str, params: tuple[object, ...] = ()) -> dict[str, object] | None:
            if "to_regclass" in sql:
                return {"relation": params[0]}
            if "FROM model_ready.view_contracts" in sql:
                return {
                    "view_version": spec.expected_view_version,
                    "contract_state": "ACTIVE",
                    "training_enabled": True,
                    "blocked_reason": None,
                    "installer_sha256": "a" * 64,
                }
            return {
                "eligible_count": 1,
                "labeled_count": 1,
                "temporal_min": "2026-01-01",
                "temporal_max": "2026-01-01",
            }

        def query(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
            if "information_schema.columns" in sql:
                return [{"column_name": name} for name in spec.required_columns]
            row = dict(_forecast_daily_rows(days=1)[0])
            row.update(self.row_overrides)
            return [row]

    with pytest.raises(ModelReadyDataError, match="does not match 'forecast_training_view'"):
        PostgresModelReadySource(_StubClient({"view_name": "wrong_view"})).load(spec, bounds)

    with pytest.raises(ModelReadyDataError, match=spec.expected_view_version):
        PostgresModelReadySource(_StubClient({"view_version": "forecast-training-view-v1"})).load(
            spec, bounds
        )

    with pytest.raises(ModelReadyDataError, match="not training eligible"):
        PostgresModelReadySource(_StubClient({"is_training_eligible": False})).load(spec, bounds)


class _UnexpectedRuntime:
    def infer(self, **_: object) -> object:
        raise AssertionError("runtime must not be called for invalid live inputs")


def _forecast_training_records() -> list[dict[str, object]]:
    rows = expand_forecast_horizon_rows(_forecast_daily_rows(days=210))
    training_as_of_time = max(row["label_maturity_time"] for row in rows)
    return [
        {
            "view_name": "forecast_training_view",
            "view_version": FORECASTOPS_FEATURE_SCHEMA_ID,
            "entity_id": row["entity_id"],
            "feature_snapshot_time": row["feature_snapshot_time"].isoformat(),
            "prediction_origin_time": row["prediction_origin_time"].isoformat(),
            "source_snapshot_ids": row["source_snapshot_ids"],
            "data_quality_score": 0.98,
            "confidence": 0.95,
            "is_training_eligible": True,
            "labels": {
                FORECASTOPS_LABEL_NAME: row["daily_net_revenue"],
            },
            "label_maturity_time": row["label_maturity_time"].isoformat(),
            "training_as_of_time": training_as_of_time.isoformat(),
            "features": {
                feature_name: row[feature_name] for feature_name in FORECASTOPS_MODEL_FEATURES
            },
        }
        for row in rows
    ]


def _forecast_daily_rows(
    *,
    days: int,
    tenant_id: str = "tenant-live-001",
    store_id: str = "store-live-001",
    source_prefix: str = "orders-live-run",
    base_revenue: float = 70_000.0,
) -> list[dict[str, object]]:
    start = date(2026, 1, 1)
    records: list[dict[str, object]] = []
    for index in range(days):
        business_date = start + timedelta(days=index)
        feature_snapshot_time = datetime.combine(
            business_date,
            datetime.min.time(),
            tzinfo=UTC,
        )
        revenue_lag_1 = base_revenue - 1_000.0 + index * 1_000.0
        records.append(
            {
                "view_name": "forecast_training_view",
                "view_version": FORECASTOPS_FEATURE_SCHEMA_ID,
                "entity_id": f"{tenant_id}:{store_id}:{business_date}",
                "date": business_date,
                "feature_snapshot_time": feature_snapshot_time,
                "prediction_origin_time": feature_snapshot_time + timedelta(microseconds=1),
                "source_snapshot_ids": [f"{source_prefix}-{index:03d}"],
                "tenant_id": tenant_id,
                "store_id": store_id,
                "is_training_eligible": True,
                "daily_net_revenue": revenue_lag_1 + 1_000.0,
                "label_maturity_time": feature_snapshot_time + timedelta(days=1),
                "revenue_lag_1": revenue_lag_1,
                "revenue_lag_7": revenue_lag_1 - 6_000.0,
                "rolling_mean_7": revenue_lag_1 - 3_000.0,
                "rolling_mean_28": revenue_lag_1 - 13_500.0,
            }
        )
    return records


def _live_forecast_input(
    *,
    tenant_id: str | None = "tenant-live-001",
    days: int = 35,
) -> ForecastInput:
    start = NOW.date() - timedelta(days=days)
    return ForecastInput(
        tenant_id=tenant_id,
        store_id="store-live-001",
        observations=tuple(
            StoreDayObservation(
                store_id="store-live-001",
                business_date=start + timedelta(days=index),
                actual_revenue=96_000.0 + index * 300.0,
                data_quality_score=0.98,
                source_snapshot_ids=(f"orders-live-score-{index:03d}",),
            )
            for index in range(days)
        ),
        prediction_origin_time=NOW,
    )
