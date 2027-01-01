from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from infra.mlflow.runtime import MlflowServerSettings, MlflowServerSettingsError
from models.shared_ml import (
    ArtifactStore,
    MetricThreshold,
    ModelAlias,
    ModelCardApproval,
    ModelStage,
    SegmentMetric,
    ValidationStatus,
    compute_content_digest,
    model_ready_receipt,
)
from models.shared_ml.oss_estimators import train_oss_estimator
from modules.learninghub import (
    DatasetQualityAdmissionError,
    InMemoryLearningHubRepository,
    LearningHubConflictError,
    LearningHubError,
    LearningHubService,
    MlflowRegistryAdapter,
    ReleaseSagaState,
    ReleaseType,
)
from product_ops.modeling.contracts import (
    MODEL_SPECS,
    DataBounds,
    ModelTrainingConfigurationError,
    ProductionTrainingSettings,
    compress_snapshot,
    content_snapshot_id,
    require_approval_document,
    require_production_database_url,
    snapshot_payload,
)
from product_ops.modeling.install_views import (
    MODEL_READY_SQL_PATH,
    ModelReadyViewInstaller,
)
from product_ops.modeling.install_views import (
    main as install_views_main,
)
from product_ops.modeling.release import (
    BoundedModelTrainingRelease,
    _model_card,
    _regression_metrics,
    _temporal_split,
    _validate_regression_temporally,
    _validate_survival_temporally,
    prepare_model_rows,
)
from product_ops.modeling.release import (
    main as release_main,
)
from product_ops.modeling.storage import (
    GcsArtifactStore,
    GcsObject,
    LoadedModelReadyRows,
    ModelReadyDataError,
    PostgresModelReadySource,
)
from shared.governance import (
    MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
    DecisionPolicy,
    InMemoryDecisionPolicyRepository,
    default_model_performance_drift_policy,
)
from shared.infrastructure.persistence import (
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from tests.integration._learninghub_fixtures import (
    DEFAULT_MODEL_NAME,
    dataset_rows,
    model_card,
    model_performance_policy_for_model,
    model_version,
    prepare_candidate,
)
from tests.integration._model_publish_flag_fixture import enable_model_publish


class FakeGcsTransport:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, GcsObject]] = {}

    def upload(
        self,
        *,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str,
        metadata: dict[str, str],
    ) -> GcsObject:
        identity = (bucket, key)
        existing = self.objects.get(identity)
        if existing is not None:
            assert existing[0] == data
            return existing[1]
        obj = GcsObject(
            bucket=bucket,
            key=key,
            generation="1",
            size_bytes=len(data),
            metadata=dict(metadata),
        )
        self.objects[identity] = (bytes(data), obj)
        return obj

    def download(self, *, bucket: str, key: str) -> bytes:
        return self.objects[(bucket, key)][0]

    def head(self, *, bucket: str, key: str) -> GcsObject | None:
        stored = self.objects.get((bucket, key))
        return stored[1] if stored else None


class FakeQueryClient:
    def __init__(
        self,
        *,
        columns: tuple[str, ...],
        rows: list[dict[str, Any]] | None = None,
        exists: bool = True,
        registry_exists: bool = True,
        contract_trainable: bool = True,
        contract_version: str = "forecast-training-view-v4",
        blocked_reason: str | None = None,
    ) -> None:
        self.columns = columns
        self.rows = rows or []
        self.exists = exists
        self.registry_exists = registry_exists
        self.contract_trainable = contract_trainable
        self.contract_version = contract_version
        self.blocked_reason = blocked_reason
        self.load_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.stats_sql: str | None = None

    def query_one(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None:
        if "to_regclass" in sql:
            if params[0] == "model_ready.view_contracts":
                return {
                    "relation": ("model_ready.view_contracts" if self.registry_exists else None)
                }
            return {"relation": params[0] if self.exists else None}
        if "FROM model_ready.view_contracts" in sql:
            return {
                "view_version": self.contract_version,
                "contract_state": ("ACTIVE" if self.contract_trainable else "BLOCKED"),
                "training_enabled": self.contract_trainable,
                "blocked_reason": self.blocked_reason,
                "installer_sha256": "b" * 64,
            }
        self.stats_sql = sql
        return {
            "eligible_count": len(self.rows),
            "labeled_count": len(self.rows),
            "quality_measured_count": sum(
                row.get("data_quality_score") is not None and row.get("confidence") is not None
                for row in self.rows
            ),
            "temporal_min": "2026-01-01",
            "temporal_max": "2026-06-30",
        }

    def query(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        if "information_schema.columns" in sql:
            return [{"column_name": name} for name in self.columns]
        self.load_calls.append((sql, params))
        return self.rows[: int(params[-1])]


class FakeInstallationClient:
    def __init__(
        self,
        *,
        missing_relations: tuple[str, ...] = (),
    ) -> None:
        from product_ops.modeling.install_views import PREREQUISITE_COLUMNS

        self.columns = {
            relation: tuple(columns) for relation, columns in PREREQUISITE_COLUMNS.items()
        }
        self.relations = set(self.columns) - set(missing_relations)
        self.executions: list[tuple[str, tuple[Any, ...]]] = []
        self.transactions = 0
        self.transaction_active = False
        self.verification_transaction_states: list[bool] = []
        self.contracts: dict[str, dict[str, Any]] = {}
        self.prerequisite_counts = {
            "total_store_rows": 250,
            "stores_with_opened_on": 220,
            "stores_missing_opened_on": 30,
            "stores_missing_address": 5,
            "stores_missing_coordinates": 10,
            "stores_missing_h3_res_9": 12,
            "stores_missing_format": 3,
            "sitescore_anchor_prerequisite_rows": 205,
            "heatzone_cell_prerequisite_rows": 201,
            "successful_twd_transaction_rows": 10_000,
        }

    @contextmanager
    def transaction(self) -> Any:
        self.transactions += 1
        self.transaction_active = True
        try:
            yield self
        finally:
            self.transaction_active = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.executions.append((sql, params))
        if "CREATE OR REPLACE VIEW model_ready.forecast_training_view" in sql:
            from product_ops.modeling.install_views import (
                ACTIVE_VIEW_CONTRACTS,
                FORECAST_INPUT_RELATIONS,
            )

            for relation_name, columns in FORECAST_INPUT_RELATIONS.items():
                if f"CREATE OR REPLACE VIEW {relation_name} AS" in sql:
                    self.relations.add(relation_name)
                    self.columns[relation_name] = columns

            for relation_name, version in ACTIVE_VIEW_CONTRACTS.items():
                self.relations.add(relation_name)
                self.contracts[relation_name] = {
                    "relation_name": relation_name,
                    "view_name": relation_name.rsplit(".", 1)[-1],
                    "view_version": version,
                    "contract_state": "ACTIVE",
                    "training_enabled": True,
                    "blocked_reason": None,
                    "installer_sha256": None,
                }
            official_ready = {
                "external_data.real_estate_transactions",
                "external_data.real_estate_ingestion_runs",
            }.issubset(self.relations)
            if official_ready:
                self.relations.add(
                    "model_ready.listing_property_valuation_view"
                )
            self.contracts["model_ready.valuation_view"] = {
                "relation_name": "model_ready.valuation_view",
                "view_name": "valuation_view",
                "view_version": "valuation-view-v1",
                "contract_state": "BLOCKED",
                "training_enabled": False,
                "blocked_reason": (
                    "MATURE_REALIZED_TRANSACTION_OUTCOME_RELATION_MISSING"
                ),
                "installer_sha256": None,
            }
            self.contracts["model_ready.listing_property_valuation_view"] = {
                "relation_name": "model_ready.listing_property_valuation_view",
                "view_name": "listing_property_valuation_view",
                "view_version": "listing-property-valuation-view-v2",
                "contract_state": "ACTIVE" if official_ready else "BLOCKED",
                "training_enabled": official_ready,
                "blocked_reason": (
                    None
                    if official_ready
                    else "OFFICIAL_REAL_ESTATE_OUTCOME_RELATION_MISSING"
                ),
                "installer_sha256": None,
            }
            self.contracts["model_ready.avm_liquidity_training_view"] = {
                "relation_name": "model_ready.avm_liquidity_training_view",
                "view_name": "avm_liquidity_training_view",
                "view_version": "avm-liquidity-training-view-v1",
                "contract_state": "BLOCKED",
                "training_enabled": False,
                "blocked_reason": (
                    "OFFICIAL_SALE_OUTCOME_HAS_NO_MARKETING_INTERVAL"
                ),
                "installer_sha256": None,
            }
        if sql.startswith("UPDATE model_ready.view_contracts"):
            for relation_name in params[1:]:
                if relation_name in self.contracts:
                    self.contracts[relation_name]["installer_sha256"] = params[0]

    def query_one(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None:
        if "to_regclass" in sql:
            if str(params[0]).startswith("model_ready."):
                self.verification_transaction_states.append(self.transaction_active)
            return {"relation": params[0] if params[0] in self.relations else None}
        if "AS total_store_rows" in sql:
            return dict(self.prerequisite_counts)
        return None

    def query(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        if "information_schema.columns" in sql:
            relation = f"{params[0]}.{params[1]}"
            return [{"column_name": column} for column in self.columns.get(relation, ())]
        if "FROM model_ready.view_contracts" in sql:
            self.verification_transaction_states.append(self.transaction_active)
            return [
                dict(self.contracts[relation])
                for relation in sorted(params or self.contracts)
                if relation in self.contracts
            ]
        return []


def _production_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "ODAY_DATABASE_URL",
        "postgresql://runtime-user@10.20.30.40:5432/oday_models",
    )
    monkeypatch.setenv(
        "MLFLOW_TRACKING_URI",
        "https://mlflow.internal.oday.invalid",
    )
    monkeypatch.setenv(
        "ODP_MODEL_ARTIFACT_ROOT",
        "gs://oday-model-artifacts/production",
    )
    monkeypatch.setenv("ODP_RELEASE_COMMIT_SHA", "0123456789abcdef")
    monkeypatch.setenv("ODP_MODEL_TRAINING_ACTOR", "ml-training-operator")


def test_production_database_url_accepts_only_a_named_cloud_sql_socket() -> None:
    cloud_sql_url = (
        "postgresql://oday_app:secret@/oday_app"
        "?host=/cloudsql/alfaloop-data-project:asia-east1:oday-plus-dev-postgres"
    )
    assert require_production_database_url(cloud_sql_url) == cloud_sql_url

    with pytest.raises(
        ModelTrainingConfigurationError,
        match="rejects localhost",
    ):
        require_production_database_url("postgresql://oday_app:secret@/oday_app")

    with pytest.raises(
        ModelTrainingConfigurationError,
        match="rejects localhost",
    ):
        require_production_database_url(
            "postgresql://oday_app:secret@/oday_app?host=/tmp/postgres.sock"
        )


def test_api_runtime_declares_the_production_gcs_client() -> None:
    dependencies = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    assert any(dependency.startswith("google-cloud-storage") for dependency in dependencies)


def _approval(**changes: str) -> dict[str, object]:
    payload: dict[str, object] = {
        "approval_id": "MRB-2026-0017",
        "model_name": "forecast_revenue_interval",
        "model_version": "2026.07.24.1",
        "decision": "approved",
        "approver": "reviewer-17",
        "role": "model-review-board",
        "approved_at": "2026-07-24T12:00:00Z",
        "release_type": "shadow",
        "reason": "Temporal and segment validation accepted",
    }
    payload.update(changes)
    return payload


def _raw_forecast_rows(count: int = 120) -> list[dict[str, Any]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    for index in range(count):
        observed = start + timedelta(days=index // 2)
        store_id = f"store-{index % 2 + 1}"
        label = 1000.0 + index * 5.0
        rows.append(
            {
                "view_name": "forecast_training_view",
                "view_version": "forecast-training-view-v4",
                "entity_id": store_id,
                "tenant_id": "tenant-1",
                "feature_snapshot_time": observed,
                "prediction_origin_time": observed + timedelta(microseconds=1),
                "label_maturity_time": observed + timedelta(days=1),
                "source_snapshot_ids": [f"snapshot-{index:04d}"],
                "data_quality_score": 1.0,
                "confidence": 1.0,
                "is_training_eligible": True,
                "date": observed.date(),
                "store_id": store_id,
                "daily_net_revenue": label,
                "revenue_lag_1": label - 5.0,
                "revenue_lag_7": label - 35.0,
                "rolling_mean_7": label - 20.0,
                "rolling_mean_28": label - 70.0,
            }
        )
    return rows


def _loaded(rows: list[dict[str, Any]]) -> LoadedModelReadyRows:
    return LoadedModelReadyRows(
        rows=tuple(rows),
        relation="model_ready.forecast_training_view",
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            1000,
        ),
        query_sha256="a" * 64,
        as_of_time=datetime(2026, 8, 1, tzinfo=UTC),
    )


def test_mlflow_server_rejects_sqlite_localhost_and_non_gcs() -> None:
    with pytest.raises(MlflowServerSettingsError, match="remote PostgreSQL"):
        MlflowServerSettings(
            backend_store_uri="sqlite:////tmp/mlflow.db",
            default_artifact_root="gs://oday-models/production",
            allowed_hosts="mlflow.internal.oday.invalid",
        ).validate()
    with pytest.raises(MlflowServerSettingsError, match="localhost"):
        MlflowServerSettings(
            backend_store_uri="postgresql://user@localhost/mlflow",
            default_artifact_root="gs://oday-models/production",
            allowed_hosts="mlflow.internal.oday.invalid",
        ).validate()
    with pytest.raises(MlflowServerSettingsError, match="gs://"):
        MlflowServerSettings(
            backend_store_uri="postgresql://user@10.0.0.3/mlflow",
            default_artifact_root="file:///tmp/mlruns",
            allowed_hosts="mlflow.internal.oday.invalid",
        ).validate()


def test_mlflow_server_command_uses_remote_backend_and_disables_artifact_proxy() -> None:
    settings = MlflowServerSettings(
        backend_store_uri="postgresql://runtime@10.0.0.3/mlflow",
        default_artifact_root="gs://oday-models/production",
        allowed_hosts="mlflow.internal.oday.invalid",
    )
    command = settings.server_command()
    assert command[:2] == ("mlflow", "server")
    assert "--no-serve-artifacts" in command
    assert "--allowed-hosts" in command
    assert "sqlite" not in " ".join(command)
    assert "file://" not in " ".join(command)
    assert settings.backend_store_uri not in command


def test_mlflow_server_accepts_only_exact_cloud_sql_socket_binding() -> None:
    instance = "alfaloop-data-project:asia-east1:oday-plus-dev-postgres"
    backend = f"postgresql://runtime:secret@/mlflow?host=/cloudsql/{instance}"
    settings = MlflowServerSettings(
        backend_store_uri=backend,
        default_artifact_root="gs://oday-models/production",
        allowed_hosts="oday-mlflow.internal",
        cloud_sql_instance=instance,
    )
    settings.validate()

    with pytest.raises(MlflowServerSettingsError, match="exact"):
        MlflowServerSettings(
            backend_store_uri=backend,
            default_artifact_root="gs://oday-models/production",
            allowed_hosts="oday-mlflow.internal",
        ).validate()
    with pytest.raises(MlflowServerSettingsError, match="exact"):
        MlflowServerSettings(
            backend_store_uri=backend,
            default_artifact_root="gs://oday-models/production",
            allowed_hosts="oday-mlflow.internal",
            cloud_sql_instance=("alfaloop-data-project:asia-east1:different-postgres"),
        ).validate()


def test_production_training_settings_fail_closed_on_local_or_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _production_env(monkeypatch)
    assert ProductionTrainingSettings.from_environment().redacted_summary() == {
        "database_host": "10.20.30.40",
        "database_name": "oday_models",
        "mlflow_host": "mlflow.internal.oday.invalid",
        "artifact_bucket": "oday-model-artifacts",
        "artifact_prefix": "production",
        "git_sha": "0123456789abcdef",
        "actor": "ml-training-operator",
    }
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://localhost:5000")
    with pytest.raises(ModelTrainingConfigurationError, match="https"):
        ProductionTrainingSettings.from_environment()
    _production_env(monkeypatch)
    monkeypatch.setenv("ODP_MODEL_ARTIFACT_ROOT", "gs://example-bucket/change-me")
    with pytest.raises(ModelTrainingConfigurationError, match="placeholder"):
        ProductionTrainingSettings.from_environment()


def test_model_ready_sql_is_real_causal_and_activates_supported_outcomes() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    lowered = sql.lower()
    assert "from core.transactions as txn" in lowered
    assert "inner join core.stores as store" in lowered
    assert "data_plane.canonical_lineage" in lowered
    assert "txn.transaction_status = 'succeeded'" in lowered
    # Every feature frame is a date range ending the day before the target; the
    # daily history is read once, never re-joined to itself per target row.
    forecast_view = lowered.split("create or replace view model_ready.forecast_training_view as", 1)[
        1
    ].split("comment on view", 1)[0]
    assert "partition by tenant_id, store_id order by date" in forecast_view
    assert sorted(re.findall(r"range between (.+? preceding) and (.+?)\s*\)", forecast_view)) == [
        ("'1 day' preceding", "'1 day' preceding"),
        ("'28 days' preceding", "'1 day' preceding"),
        ("'28 days' preceding", "current row"),
        ("'7 days' preceding", "'1 day' preceding"),
        ("'7 days' preceding", "'7 days' preceding"),
    ]
    assert "rows between" not in forecast_view
    # Both unnest calls unpack snapshot IDs the row already carries: mismatched, then all.
    assert re.findall(r"(?:from|join) (?!lateral)([\w.]+)", forecast_view) == [
        "model_ready.forecast_store_days", "mature_daily",
        "unnest", "causal_window", "unnest", "point_in_time",
    ]
    assert "daily_net_revenue" in lowered
    assert "feature_snapshot_time" in lowered
    assert "prediction_origin_time" in lowered
    assert "label_maturity_time" in lowered
    assert "is_training_eligible" in lowered
    assert "tenant_id" in lowered
    assert "store_id" in lowered
    assert "forecast-training-view-v4" in lowered
    assert "forecast-training-view-v3" not in lowered
    assert "authoritative_order_partitions" in lowered
    assert "proof.run_id = ingestion.run_id" in lowered
    assert "predecessor.window_start = successor.window_start" in lowered
    assert "predecessor.window_end = successor.window_end" in lowered
    assert "proof.finished_at >= ingestion.finished_at" in lowered
    assert "source_txn.source_partition_finished_at" in lowered
    assert "left join data_plane.transaction_authority as authority" in lowered
    assert "lineage.source_snapshot_id = authority.source_snapshot_id" in lowered
    assert "from data_plane.quarantined_records as quarantine" in lowered
    assert "and quarantine.resolved_at is null" in lowered
    daily_proof = lowered.split("mature_daily as (", 1)[1].split("ready_daily as (", 1)[0]
    assert "proof.partition_key = transaction_daily.date::text" not in daily_proof
    assert "proof.calendar_timezone = transaction_daily.calendar_timezone" in daily_proof
    assert "proof.window_start = transaction_daily.date::timestamp at time zone transaction_daily.calendar_timezone" in daily_proof
    assert "proof.window_end = (transaction_daily.date + 1)::timestamp at time zone transaction_daily.calendar_timezone" in daily_proof
    assert "from model_ready.forecast_store_days\n    where calendar_timezone = 'utc'" in lowered
    assert "prior_complete_day_count_28 = 28" in lowered
    assert "'prior_source_not_complete'" in lowered
    assert "split_part(completion.partition_key, '__'" not in lowered
    partition_validation = lowered.split("authoritative_order_partitions as (", 1)[1].split(
        "settled_order_runs as (", 1
    )[0]
    assert "chunk.finished_at <= completion.finished_at" not in partition_validation
    assert "settlement.completion_run_id = completion.run_id" in partition_validation
    assert "orders_scope.settled as source_scope_settled" in daily_proof
    assert "and source_scope_settled" in lowered
    assert "proof.run_id = ingestion.run_id" in lowered
    assert "from external_data.real_estate_transactions as outcome" in lowered
    assert "external_data.real_estate_ingestion_runs as ingestion" in lowered
    assert "government-open-data-license-v1" in lowered
    assert "total_price_twd::double precision as realized_transaction_price" in lowered
    assert "listing-property-valuation-view-v2" in lowered
    assert "listing-property-valuation-view-v1" not in lowered
    assert "official_sale_outcome_has_no_marketing_interval" in lowered
    assert "mature_realized_transaction_outcome_relation_missing" in lowered
    assert "mature_liquidity_event_relation_missing" in lowered
    assert "create or replace view model_ready.candidate_site_view" in lowered
    assert "candidate-site-view-v2" in lowered
    assert "realized_90d_net_revenue" in lowered
    assert "anchor.feature_cutoff_time - interval '91 days'" in lowered
    assert "anchor.feature_cutoff_time - interval '1 day'" in lowered
    assert "day.partition_date >= anchor.opened_on - 91" in lowered
    assert "day.partition_date < anchor.opened_on - 1" in lowered
    assert "create or replace view model_ready.heatzone_training_view" in lowered
    assert "heatzone-training-view-v2" in lowered
    assert "realized_28d_cell_net_revenue" in lowered
    assert "origin.feature_cutoff_time - interval '91 days'" in lowered
    assert "origin.feature_cutoff_time - interval '29 days'" in lowered
    assert "origin.feature_cutoff_time - interval '1 day'" in lowered
    assert "day.partition_date >= origin.origin_date - 91" in lowered
    assert "day.partition_date < origin.origin_date - 1" in lowered
    # Events and both label bounds share one sorted set of instants, so the label
    # window stays [feature_cutoff_time, label_window_end). Comments are removed
    # first: only executed SQL can satisfy these checks.
    heatzone = lowered.split("create or replace view model_ready.heatzone_training_view", 1)[1]
    heatzone = heatzone.split("comment on view model_ready.heatzone_training_view", 1)[0]
    heatzone = " ".join(re.sub(r"--[^\n]*", "", heatzone).split())
    for shared_instants in (
        "origin.feature_cutoff_time + interval '28 days' as label_window_end",
        "array_agg(distinct bound.instant order by bound.instant) as instants",
        "(origin.feature_cutoff_time), (origin.label_window_end) ) as bound (instant)",
        "width_bucket(source_txn.event_time, bounds.instants) as event_segment",
        "from transaction_source as source_txn cross join window_bounds as bounds",
        "width_bucket(origin.feature_cutoff_time, bounds.instants) as label_first_segment",
        "width_bucket(origin.label_window_end, bounds.instants) as label_end_segment",
        "from origin_window as origin cross join window_bounds as bounds",
    ):
        assert heatzone.count(shared_instants) == 1, shared_instants
    # Lower bound included by the label's own filter, upper bound excluded by the join.
    assert (
        "sum(sales.net_revenue) filter ( where sales.event_segment >= origin.label_first_segment )"
        " as realized_28d_cell_net_revenue"
    ) in heatzone
    assert (
        "sales.event_segment < origin.label_end_segment group by origin.cell_origin_id"
    ) in heatzone
    assert "event_segment > origin.label_first_segment" not in heatzone
    assert "event_segment <= origin.label_end_segment" not in heatzone
    assert "count(distinct day.partition_date)" in lowered
    assert "identity_available_at < feature_cutoff_time" in lowered
    assert "authority.source_kind = 'orders'" in lowered
    assert "ingestion.reconciled" in lowered
    assert "ingestion.partition_complete" in lowered
    assert "from data_plane.place_geography as place" in lowered
    assert "place.valid_from <= txn.event_time" in lowered
    assert "create or replace view model_ready.valuation_view" not in lowered
    assert "create or replace view model_ready.avm_liquidity_training_view" not in lowered
    assert "asset.valuation_runs" not in lowered
    assert "expansion.site_score_runs" not in lowered
    for prohibited in ("generate_series(", "random(", "setseed(", "create table as"):
        assert prohibited not in lowered


def test_model_ready_view_installer_preflights_and_applies_one_sql_transaction() -> None:
    client = FakeInstallationClient()
    client.contracts["model_ready.unrelated_view"] = {
        "relation_name": "model_ready.unrelated_view",
        "view_name": "unrelated_view",
        "view_version": "unrelated-v1",
        "contract_state": "ACTIVE",
        "training_enabled": True,
        "blocked_reason": None,
        "installer_sha256": "unchanged",
    }
    installer = ModelReadyViewInstaller(client)
    preflight = installer.preflight()
    assert preflight.ready
    inventory = preflight.to_dict()
    assert inventory["optional_outcome_models"]["sitescore"]["contract_installable"] is True
    assert inventory["optional_outcome_models"]["heatzone"]["contract_installable"] is True
    # Installable is not trainable: the official source measures neither score.
    assert inventory["optional_outcome_models"]["listing_property_avm"] == {
        "contract_installable": True,
        "trainable": False,
        "reason": "MODEL_READY_QUALITY_UNMEASURED",
    }
    assert (
        inventory["eligible_row_prerequisite_evidence"]["counts"]["stores_missing_opened_on"] == 30
    )
    result = installer.install()
    assert result["status"] == "installed"
    assert result["forecast"]["view_version"] == "forecast-training-view-v4"
    assert result["listing_property_avm"]["view_version"] == "listing-property-valuation-view-v2"
    assert result["optional_outcome_models_trainable"]["listing_property_avm"] is False
    assert result["sql_sha256"] == hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest()
    assert set(result["active_contracts"]) == {
        "model_ready.forecast_training_view",
        "model_ready.candidate_site_view",
        "model_ready.heatzone_training_view",
    }
    assert all(
        contract["installer_sha256"] == result["sql_sha256"]
        for contract in result["active_contracts"].values()
    )
    assert result["eligible_row_prerequisite_evidence"]["sitescore_anchor_prerequisite_rows"] == 205
    assert result["minimum_data_checks"] == "trainer"
    assert client.transactions == 1
    assert client.contracts["model_ready.unrelated_view"]["installer_sha256"] == "unchanged"
    assert client.verification_transaction_states
    assert all(client.verification_transaction_states)
    assert any("pg_advisory_xact_lock" in statement for statement, _params in client.executions)


def test_model_ready_view_preflight_requires_opening_and_geo_columns() -> None:
    client = FakeInstallationClient()
    client.columns["core.stores"] = tuple(
        column for column in client.columns["core.stores"] if column != "opened_on"
    )
    client.columns["data_plane.place_geography"] = tuple(
        column for column in client.columns["data_plane.place_geography"] if column != "h3_res_9"
    )

    preflight = ModelReadyViewInstaller(client).preflight()

    assert not preflight.ready
    assert preflight.missing_columns == {
        "core.stores": ("opened_on",),
        "data_plane.place_geography": ("h3_res_9",),
    }
    assert preflight.prerequisite_counts == {}


@pytest.mark.parametrize(
    ("relation", "column"),
    (
        ("data_plane.ingestion_runs", "source_database"),
        ("data_plane.ingestion_runs", "started_at"),
        ("data_plane.ingestion_runs", "resumed_from"),
        ("data_plane.ingestion_runs", "window_start"),
        ("data_plane.ingestion_runs", "window_end"),
        ("data_plane.ingestion_runs", "source_checksum"),
        ("data_plane.ingestion_runs", "raw_checksum"),
        ("data_plane.ingestion_runs", "canonical_checksum"),
        ("data_plane.canonical_lineage", "content_sha256"),
        ("data_plane.quarantined_records", "run_id"),
    ),
)
def test_model_ready_sql_recovery_prerequisites_fail_closed(
    relation: str,
    column: str,
) -> None:
    client = FakeInstallationClient()
    client.columns[relation] = tuple(
        name for name in client.columns[relation] if name != column
    )
    installer = ModelReadyViewInstaller(client)
    preflight = installer.preflight()
    assert not preflight.ready
    assert preflight.missing_columns == {relation: (column,)}
    with pytest.raises(RuntimeError, match="prerequisites are incomplete"):
        installer.install()
    assert client.executions == []


def test_model_ready_view_install_rejects_non_active_geo_contract() -> None:
    class InactiveGeoContractClient(FakeInstallationClient):
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            super().execute(sql, params)
            if "CREATE OR REPLACE VIEW model_ready.forecast_training_view" in sql:
                self.contracts["model_ready.heatzone_training_view"]["contract_state"] = "BLOCKED"

    with pytest.raises(
        RuntimeError,
        match="model_ready.heatzone_training_view: not ACTIVE",
    ):
        client = InactiveGeoContractClient()
        ModelReadyViewInstaller(client).install()
    assert client.verification_transaction_states
    assert all(client.verification_transaction_states)


@pytest.mark.parametrize(
    ("relation", "stale_version", "message"),
    (
        (
            "model_ready.forecast_training_view",
            "forecast-training-view-v3",
            "model_ready.forecast_training_view: version mismatch",
        ),
        (
            "model_ready.listing_property_valuation_view",
            "listing-property-valuation-view-v1",
            "listing-property valuation view did not satisfy",
        ),
    ),
)
def test_model_ready_view_install_rejects_the_superseded_contract_version(
    relation: str, stale_version: str, message: str
) -> None:
    class StaleContractClient(FakeInstallationClient):
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            super().execute(sql, params)
            if "CREATE OR REPLACE VIEW model_ready.forecast_training_view" in sql:
                self.contracts[relation]["view_version"] = stale_version

    with pytest.raises(RuntimeError, match=message):
        ModelReadyViewInstaller(StaleContractClient()).install()


def test_inventory_reports_unmeasured_quality_instead_of_ready() -> None:
    spec = MODEL_SPECS["forecastops"]
    measured_zero = [
        {**row, "data_quality_score": 0.0, "confidence": 0.0} for row in _raw_forecast_rows(120)
    ]
    unmeasured = [{**row, "confidence": None} for row in measured_zero]
    partial = [*unmeasured[:40], *measured_zero[40:]]
    for rows, measured, ready, trainable, reason in (
        (measured_zero, 120, True, True, None),
        (partial, 80, True, False, None),
        (unmeasured, 0, False, False, "MODEL_READY_QUALITY_UNMEASURED"),
    ):
        application = _policy_application(LearningHubService(), _loaded(rows))
        application.source = PostgresModelReadySource(
            FakeQueryClient(columns=spec.required_columns, rows=rows)
        )
        item = application.inventory(spec)
        assert item["labeled_row_count"] == 120
        assert item["quality_measured_row_count"] == measured
        assert item["ready"] is ready
        assert item["trainable"] is trainable
        assert item["blocked_reason"] == reason


def test_model_ready_view_install_and_inventory_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeInstallationClient(
        missing_relations=("data_plane.canonical_lineage",),
    )
    installer = ModelReadyViewInstaller(client)
    preflight = installer.preflight()
    assert not preflight.ready
    assert preflight.missing_relations == ("data_plane.canonical_lineage",)
    with pytest.raises(RuntimeError, match="prerequisites are incomplete"):
        installer.install()
    assert client.executions == []

    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user@localhost/oday")
    assert install_views_main(["inventory"]) == 2

    spec = MODEL_SPECS["forecastops"]
    source = PostgresModelReadySource(
        FakeQueryClient(
            columns=spec.required_columns,
            rows=_raw_forecast_rows(120),
            registry_exists=False,
        )
    )
    inventory = source.inventory(spec)
    assert not inventory.ready
    assert inventory.blocked_reason == "MODEL_READY_CONTRACT_REGISTRY_MISSING"
    assert inventory.to_dict()["ready"] is False


def test_model_ready_view_install_keeps_forecast_independent_of_official_data() -> None:
    client = FakeInstallationClient(
        missing_relations=(
            "external_data.real_estate_transactions",
            "external_data.real_estate_ingestion_runs",
        ),
    )
    installer = ModelReadyViewInstaller(client)

    preflight = installer.preflight()
    assert preflight.ready
    assert not preflight.official_outcomes_ready
    assert set(preflight.optional_missing_relations) == {
        "external_data.real_estate_transactions",
        "external_data.real_estate_ingestion_runs",
    }

    result = installer.install()

    assert result["forecast"]["contract_state"] == "ACTIVE"
    assert result["listing_property_avm"]["contract_state"] == "BLOCKED"
    assert (
        result["listing_property_avm"]["blocked_reason"]
        == "OFFICIAL_REAL_ESTATE_OUTCOME_RELATION_MISSING"
    )
    assert not result["optional_outcome_models_trainable"][
        "listing_property_avm"
    ]


def test_gcs_artifact_store_is_content_addressed_and_verifies_bytes() -> None:
    transport = FakeGcsTransport()
    store = GcsArtifactStore(
        "gs://oday-model-artifacts/production",
        transport,
    )
    first = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="model",
        data=b"actual-trained-model",
        metadata={"dataset_snapshot_id": "ds-001"},
    )
    second = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="model",
        data=b"actual-trained-model",
        metadata={"dataset_snapshot_id": "ds-001"},
    )
    assert first.uri.startswith("gs://oday-model-artifacts/production/models/")
    assert first.content_digest.startswith("sha256:")
    assert second.uri == first.uri
    assert store.verify(first.artifact_id)
    assert store.verify_uri(first.uri, first.content_digest)
    assert store.open_artifact(first.artifact_id) == b"actual-trained-model"


def test_gcs_artifact_store_restore_artifact_reverts_slots_without_deleting_blobs() -> None:
    transport = FakeGcsTransport()
    store = GcsArtifactStore("gs://oday-model-artifacts/production", transport)
    assert isinstance(store, ArtifactStore)

    first = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="model_card",
        data=b'{"intended_use":"original"}',
        content_type="application/json",
    )
    first_created_at = first.created_at
    second = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="model_card",
        data=b'{"intended_use":"replacement"}',
        content_type="application/json",
    )
    extra = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="other",
        data=b"extra-slot-bytes",
    )
    assert second.uri != first.uri
    blobs_before = dict(transport.objects)
    assert len(blobs_before) == 3

    store.restore_artifact(first.artifact_id, first)
    store.restore_artifact(extra.artifact_id, None)

    restored = store.get_artifact(first.artifact_id)
    assert restored == first
    assert restored is not None and restored.created_at == first_created_at
    assert store.open_artifact(first.artifact_id) == b'{"intended_use":"original"}'
    assert store.verify(first.artifact_id)
    assert store.get_artifact(extra.artifact_id) is None
    assert set(transport.objects) == set(blobs_before)

    with pytest.raises(ValueError, match="cannot be restored"):
        store.restore_artifact(first.artifact_id, replace(first, artifact_id="wrong/id/model_card"))
    assert store.get_artifact(first.artifact_id) == first

    outside_prefix = replace(first, uri="gs://other-bucket/production/models/missing")
    with pytest.raises(ValueError, match="cannot be restored"):
        store.restore_artifact(first.artifact_id, outside_prefix)
    assert store.get_artifact(first.artifact_id) == first

    # Put a distinct current slot so failed restores prove the slot is untouched.
    overwritten = store.put_artifact(
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        kind="model_card",
        data=b'{"intended_use":"replacement"}',
        content_type="application/json",
    )
    corrupted_key = ("oday-model-artifacts", first.uri.removeprefix("gs://oday-model-artifacts/"))
    corrupted_bytes, corrupted_obj = transport.objects[corrupted_key]
    transport.objects[corrupted_key] = (b"tampered-bytes", corrupted_obj)
    with pytest.raises(ValueError, match="cannot be restored"):
        store.restore_artifact(first.artifact_id, first)
    assert store.get_artifact(first.artifact_id) == overwritten

    transport.objects.pop(corrupted_key)
    with pytest.raises(ValueError, match="cannot be restored"):
        store.restore_artifact(first.artifact_id, first)
    assert store.get_artifact(first.artifact_id) == overwritten

    transport.objects[corrupted_key] = (corrupted_bytes, corrupted_obj)
    store.restore_artifact(first.artifact_id, first)
    assert store.get_artifact(first.artifact_id) == first


@pytest.mark.parametrize("scenario", ["same-process-existing-slot", "fresh-process-no-slot"])
def test_gcs_artifact_store_registration_failure_restores_or_clears_slot(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    transport = FakeGcsTransport()
    initial_store = GcsArtifactStore("gs://oday-model-artifacts/production", transport)
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    initial_service = LearningHubService(
        repository=repository,
        registry=registry,
        artifact_store=initial_store,
    )
    registered = prepare_candidate(initial_service, "1.0.0")
    slot_id = f"{registered.model_name}/1.0.0/model_card"
    initial_slot = initial_store.get_artifact(slot_id)
    assert initial_slot is not None
    card_before = repository.get_model_card(registered.model_name, "1.0.0")
    assert card_before is not None
    validation = repository.get_validation_run(card_before.validation_run_id)
    assert validation is not None
    blobs_before = set(transport.objects)

    if scenario == "same-process-existing-slot":
        store = initial_store
        service = initial_service
        expected_slot = initial_slot
    else:
        store = GcsArtifactStore("gs://oday-model-artifacts/production", transport)
        service = LearningHubService(
            repository=repository,
            registry=registry,
            artifact_store=store,
        )
        assert store.get_artifact(slot_id) is None
        expected_slot = None

    transition = registry._transition_mlflow_stage

    def fail_once(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(registry, "_transition_mlflow_stage", transition)
        raise RuntimeError("mlflow stage transition failed")

    monkeypatch.setattr(registry, "_transition_mlflow_stage", fail_once)

    with pytest.raises(RuntimeError, match="mlflow stage transition failed"):
        service.register_model_version(
            model_version=registered,
            model_card=replace(card_before, intended_use="rejected intended use"),
            validation_run=validation,
        )

    actual_slot = store.get_artifact(slot_id)
    assert actual_slot == expected_slot
    if expected_slot is not None:
        assert actual_slot is not None
        assert actual_slot.created_at == initial_slot.created_at
        payload = store.open_artifact(slot_id)
        assert payload is not None
        assert json.loads(payload)["intended_use"] == card_before.intended_use
    assert repository.get_model_card(registered.model_name, "1.0.0") == card_before
    assert blobs_before.issubset(set(transport.objects))
    assert len(transport.objects) > len(blobs_before)


def test_model_ready_inventory_reports_missing_realized_labels() -> None:
    spec = MODEL_SPECS["avm"]
    columns = tuple(
        name
        for name in spec.required_columns
        if name not in {spec.label_column, spec.temporal_column}
    )
    inventory = PostgresModelReadySource(
        FakeQueryClient(
            columns=columns,
            contract_version=spec.expected_view_version,
        )
    ).inventory(spec)
    assert not inventory.ready
    assert "realized_transaction_price" in inventory.missing_columns
    assert "realized_transaction_at" in inventory.missing_columns
    assert inventory.labeled_row_count == 0


def test_global_official_outcome_inventory_does_not_require_tenant_column() -> None:
    spec = MODEL_SPECS["listing_property_avm"]
    client = FakeQueryClient(
        columns=spec.required_columns,
        contract_version=spec.expected_view_version,
    )

    PostgresModelReadySource(client).inventory(spec)

    assert client.stats_sql is not None
    assert "NULL::text AS tenant_id" in client.stats_sql


def test_sitescore_model_spec_binds_real_opened_store_outcome_contract() -> None:
    spec = MODEL_SPECS["sitescore"]
    assert spec.expected_view_version == "candidate-site-view-v2"
    assert spec.label_column == "realized_90d_net_revenue"
    assert spec.temporal_column == "opened_on"
    assert spec.label_maturity_column == "label_maturity_time"
    assert spec.segment_column == "target_format_code"
    assert {
        "tenant_id",
        "store_id",
        "h3_index",
        "prior_90d_cell_net_revenue",
        "prior_90d_cell_transaction_count",
        "prior_90d_cell_store_count",
    } <= set(spec.required_columns)
    assert {"rent_amount", "area_ping", "frontage_m", "rent_per_ping"}.isdisjoint(
        spec.required_columns
    )
    assert spec.output_transform == {
        "version": "sitescore-90d-net-revenue-to-mature-monthly-v1",
        "kind": "fixed_horizon_sum_to_monthly_rate",
        "input_unit": "TWD_NET_REVENUE_90D",
        "output_unit": "TWD_NET_REVENUE_MONTHLY",
        "horizon_days": 90,
        "days_per_month": 30.4375,
    }


def test_heatzone_model_spec_binds_real_point_in_time_cell_outcome_contract() -> None:
    spec = MODEL_SPECS["heatzone"]
    assert spec.algorithm == "catboost_regressor"
    assert spec.model_name == "heatzone_priority"
    assert spec.expected_view_version == "heatzone-training-view-v2"
    assert spec.label_column == "realized_28d_cell_net_revenue"
    assert spec.temporal_column == "origin_date"
    assert spec.label_maturity_column == "label_maturity_time"
    assert spec.segment_column == "h3_index"
    assert {
        "tenant_id",
        "h3_index",
        "prior_28d_cell_net_revenue",
        "prior_90d_cell_net_revenue",
        "prior_28d_transaction_count",
        "prior_90d_transaction_count",
        "prior_90d_transaction_days",
    } <= set(spec.required_columns)
    assert {
        "poi_count",
        "competitor_count",
        "active_listing_count",
        "median_listing_rent",
    }.isdisjoint(spec.required_columns)
    assert spec.output_transform == {
        "version": "heatzone-28d-revenue-percentile-priority-v1",
        "kind": "batch_percentile_rank",
        "input_unit": "TWD_NET_REVENUE_28D",
        "output_unit": "PRIORITY_SCORE_0_100",
        "direction": "higher_is_better",
        "tie_method": "average",
    }


def test_postgres_source_uses_bounded_ordered_query() -> None:
    spec = MODEL_SPECS["forecastops"]
    rows = _raw_forecast_rows(4)
    client = FakeQueryClient(columns=spec.required_columns, rows=rows)
    source = PostgresModelReadySource(client)
    bounds = DataBounds(
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
        3,
    )
    loaded = source.load(spec, bounds)
    assert len(loaded.rows) == 3
    sql, params = client.load_calls[-1]
    assert "is_training_eligible = true" in sql
    assert "daily_net_revenue IS NOT NULL" in sql
    assert "ORDER BY date, entity_id" in sql
    assert "LIMIT ?" in sql
    assert params == (bounds.start, bounds.end, 3)
    assert len(loaded.query_sha256) == 64


def test_prepare_rows_uses_canonical_lineage_and_never_fills_missing_features() -> None:
    rows = _raw_forecast_rows(120)
    rows[0]["rolling_mean_28"] = None
    prepared = prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(rows))
    # 120 daily rows = 60 days x 2 stores -> 33 w4 + 5 w8 horizon rows per
    # store; the store-1 day-0 origin with the missing feature drops its two
    # horizon rows.
    assert len(prepared) == 74
    first = prepared[0].mapping
    lineage = "postgres:model_ready.forecast_training_view:sha256:" + "a" * 64
    assert lineage in first["source_snapshot_ids"]
    # lineage plus the 28 daily source snapshots of the w4 observation window
    assert len(first["source_snapshot_ids"]) == 29
    assert set(first["features"]) == set(MODEL_SPECS["forecastops"].feature_columns)
    assert "daily_net_revenue" not in first["features"]
    assert first["labels"][MODEL_SPECS["forecastops"].label_name] > 0


def test_prepare_rows_rejects_mock_fixture_or_seed_lineage() -> None:
    rows = _raw_forecast_rows(120)
    rows[0]["view_version"] = "fixture-v1"
    with pytest.raises(ModelReadyDataError, match="blocked source marker"):
        prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(rows))


def test_prepare_rows_requires_source_lineage_and_strict_causal_time() -> None:
    rows = _raw_forecast_rows(120)
    rows[0]["source_snapshot_ids"] = []
    with pytest.raises(ModelReadyDataError, match="source snapshot lineage"):
        prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(rows))

    rows = _raw_forecast_rows(120)
    rows[0]["prediction_origin_time"] = rows[0]["feature_snapshot_time"]
    with pytest.raises(ModelReadyDataError, match="must precede"):
        prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(rows))


def test_production_validation_binds_versioned_policy_and_rejects_weaker_callers() -> None:
    repository = InMemoryLearningHubRepository()
    service = LearningHubService(repository=repository)
    snapshot = service.register_dataset_snapshot(
        dataset_rows(),
        dataset_snapshot_id="forecast-policy-governance",
    )
    policy = default_model_performance_drift_policy("tenant-modeling")
    application = BoundedModelTrainingRelease(
        source=SimpleNamespace(),
        service=service,
        artifact_store=GcsArtifactStore(
            "gs://oday-model-artifacts/production",
            FakeGcsTransport(),
        ),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy_repository=InMemoryDecisionPolicyRepository([policy]),
        decision_policy_tenant_id="tenant-modeling",
    )
    resolved = application._resolve_performance_policy()
    assert resolved == policy

    validation = service.validate_candidate(
        model_name=DEFAULT_MODEL_NAME,
        model_version="2026.09.02.1",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.70},
        baseline_metrics={"normalized_mae": 0.20, "p80_coverage": 0.70},
        # These legacy values are deliberately weaker than the policy rows.
        thresholds=(
            MetricThreshold(
                "normalized_mae",
                max_value=1.0,
                max_degradation=0.50,
            ),
            MetricThreshold(
                "p80_coverage",
                min_value=0.0,
                max_degradation=0.50,
            ),
        ),
        decision_policy=resolved,
    )

    assert validation.decision_policy_version_id == policy.policy_version_id
    normalized_mae = next(
        threshold
        for threshold in validation.thresholds
        if threshold.metric_name == "normalized_mae"
    )
    assert normalized_mae.max_degradation == 0.05
    assert normalized_mae.max_value == MODEL_SPECS["forecastops"].max_normalized_mae


def test_prepare_rows_allows_labels_to_mature_after_prediction_origin() -> None:
    prepared = prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(_raw_forecast_rows(120)))

    assert (
        prepared[0].mapping["feature_snapshot_time"] < prepared[0].mapping["prediction_origin_time"]
    )
    assert (
        prepared[0].mapping["prediction_origin_time"] < prepared[0].mapping["label_maturity_time"]
    )
    assert prepared[0].mapping["label_maturity_time"] <= prepared[0].mapping["training_as_of_time"]


def test_prepare_rows_rejects_labels_not_mature_at_training_as_of() -> None:
    rows = _raw_forecast_rows(120)
    for row in rows:
        row["label_maturity_time"] = datetime(2026, 8, 2, tzinfo=UTC)

    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        prepare_model_rows(MODEL_SPECS["forecastops"], _loaded(rows))


def test_temporal_validation_uses_future_holdout_and_segment_gates() -> None:
    prepared = prepare_model_rows(
        MODEL_SPECS["forecastops"],
        _loaded(_raw_forecast_rows(200)),
    )
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)
    assert max(row.temporal_value for row in training) < min(row.temporal_value for row in holdout)
    assert max(row.mapping["label_maturity_time"] for row in training) <= min(
        row.temporal_value for row in holdout
    )

    class PerfectEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            # daily revenue rises 10/day per store, so the horizon average is
            # revenue_lag_1 + 5 + 5 * (horizon_days - 1) = lag + 35 * weeks.
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return (
                tuple(value - 20.0 for value in point),
                tuple(value + 20.0 for value in point),
            )

    def trainer(**_kwargs: Any) -> Any:
        return SimpleNamespace(
            estimator=PerfectEstimator(),
            resolved_algorithm="lightgbm_quantile",
        )

    report = _validate_regression_temporally(
        MODEL_SPECS["forecastops"],
        training,
        holdout,
        trainer=trainer,
    )
    assert report.passed
    assert report.metrics["normalized_mae"] == 0.0
    assert report.metrics["p80_coverage"] == 1.0
    assert {segment["segment_value"] for segment in report.segments} == {
        "store-1",
        "store-2",
    }


def test_forecast_binding_executes_actual_lightgbm_temporal_training() -> None:
    pytest.importorskip("lightgbm")
    spec = replace(
        MODEL_SPECS["forecastops"],
        max_normalized_mae=2.0,
        min_p80_coverage=0.0,
    )
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)
    report = _validate_regression_temporally(spec, training, holdout)
    assert report.algorithm == "lightgbm_regressor"
    assert report.training_rows == len(training)
    assert report.holdout_rows == len(holdout)
    assert report.training_rows + report.holdout_rows < len(prepared)
    assert report.passed
    assert np_is_finite(report.metrics["normalized_mae"])


def test_forecast_temporal_validation_backtests_by_store_group() -> None:
    """Overlapping horizon rows of one store must share a backtest fold."""
    spec = MODEL_SPECS["forecastops"]
    assert spec.backtest_group_columns == ("tenant_id", "store_id")
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)
    captured: dict[str, Any] = {}

    class Estimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(float(row["revenue_lag_1"]) for row in rows)

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return point, point

    def trainer(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(estimator=Estimator(), resolved_algorithm="lightgbm_regressor")

    _validate_regression_temporally(spec, training, holdout, trainer=trainer)

    expected = [
        f"{row.mapping['features']['tenant_id']}|{row.mapping['features']['store_id']}"
        for row in training
    ]
    assert captured["backtest_groups"] == expected
    assert len(set(expected)) >= 2


def test_segment_validation_fails_when_holdout_has_no_sufficient_segment() -> None:
    spec = replace(MODEL_SPECS["forecastops"], minimum_segment_rows=100)
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)

    class Estimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return point, point

    report = _validate_regression_temporally(
        spec,
        training,
        holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=Estimator(),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert not report.passed
    assert "no store_id segment" in report.failed_rules[-1]


def test_temporal_validation_records_same_index_baseline_and_model_card_evidence() -> None:
    spec = MODEL_SPECS["forecastops"]
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)
    first_holdout_time = min(row.temporal_value for row in holdout)
    first_holdout_prediction_origin = min(
        row.mapping["prediction_origin_time"] for row in holdout
    )
    assert all(
        row.mapping["label_maturity_time"] <= min(first_holdout_time, first_holdout_prediction_origin)
        for row in training
    )
    training_mean = sum(
        float(row.mapping["labels"][spec.label_name]) for row in training
    ) / len(training)

    class OffsetEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"]) + 15.0
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return (
                tuple(value - 20.0 for value in point),
                tuple(value + 20.0 for value in point),
            )

    report = _validate_regression_temporally(
        spec,
        training,
        holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=OffsetEstimator(),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert report.passed
    assert report.baseline_name == "temporal_training_mean"
    assert report.excluded_segments == ()

    holdout_actuals = [float(row.mapping["labels"][spec.label_name]) for row in holdout]
    holdout_abs_sum = sum(abs(y) for y in holdout_actuals)
    assert report.metrics["mae"] == pytest.approx(15.0)
    assert report.metrics["bias"] == pytest.approx(15.0)
    assert report.metrics["wape"] == pytest.approx((15.0 * len(holdout)) / holdout_abs_sum)
    assert report.metrics["normalized_mae"] == pytest.approx(report.metrics["wape"])
    assert report.metrics["p80_coverage"] == pytest.approx(1.0)

    baseline_abs_error = sum(abs(training_mean - y) for y in holdout_actuals)
    baseline_signed_error = sum(training_mean - y for y in holdout_actuals)
    assert report.baseline_metrics["mae"] == pytest.approx(baseline_abs_error / len(holdout))
    assert report.baseline_metrics["bias"] == pytest.approx(baseline_signed_error / len(holdout))
    assert report.baseline_metrics["wape"] == pytest.approx(baseline_abs_error / holdout_abs_sum)
    assert report.baseline_metrics["normalized_mae"] == pytest.approx(
        report.baseline_metrics["wape"]
    )
    assert report.baseline_metrics["p80_coverage"] is None

    assert report.evaluation_evidence["same_holdout_index"] is True
    assert report.evaluation_evidence["training_labels_mature_at_cutoff"] is True
    assert report.evaluation_evidence["record_count"] == len(holdout)
    assert report.evaluation_evidence["baseline"]["prediction_sum"] == pytest.approx(
        training_mean * len(holdout)
    )
    assert report.evaluation_evidence["baseline"]["interval_available"] is False
    assert (
        report.evaluation_evidence["baseline"]["interval_unavailable_reason"]
        == "baseline_prediction_interval_unavailable"
    )
    assert report.comparison["point_metrics_comparable"] is True
    assert report.comparison["wape_comparable"] is True
    assert report.comparison["mae_delta"] == pytest.approx(
        report.metrics["mae"] - report.baseline_metrics["mae"]
    )
    assert report.comparison["wape_delta"] == pytest.approx(
        report.metrics["wape"] - report.baseline_metrics["wape"]
    )
    assert report.comparison["bias_delta"] == pytest.approx(
        report.metrics["bias"] - report.baseline_metrics["bias"]
    )
    assert report.comparison["interval_coverage_comparable"] is False
    assert report.comparison["p80_coverage_delta"] is None
    assert (
        report.comparison["interval_coverage_non_comparable_reason"]
        == "baseline_prediction_interval_unavailable"
    )

    assert len(report.segments) == 2
    for segment in report.segments:
        store_rows = [
            row for row in holdout if row.segment_value == segment["segment_value"]
        ]
        seg_actuals = [float(row.mapping["labels"][spec.label_name]) for row in store_rows]
        seg_abs_sum = sum(abs(y) for y in seg_actuals)
        seg_base_abs_err = sum(abs(training_mean - y) for y in seg_actuals)
        assert segment["record_count"] == len(store_rows)
        assert segment["metrics"]["mae"] == pytest.approx(15.0)
        assert segment["metrics"]["bias"] == pytest.approx(15.0)
        assert segment["metrics"]["wape"] == pytest.approx(
            (15.0 * len(store_rows)) / seg_abs_sum
        )
        assert segment["metrics"]["p80_coverage"] == pytest.approx(1.0)
        assert segment["baseline_metrics"]["mae"] == pytest.approx(
            seg_base_abs_err / len(store_rows)
        )
        assert segment["baseline_metrics"]["wape"] == pytest.approx(
            seg_base_abs_err / seg_abs_sum
        )
        assert segment["baseline_metrics"]["p80_coverage"] is None
        assert segment["evidence"]["same_holdout_index"] is True
        assert segment["comparison"]["wape_comparable"] is True
        assert segment["comparison"]["interval_coverage_comparable"] is False

    serialized_report = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    assert serialized_report["baseline_name"] == "temporal_training_mean"
    assert len(serialized_report["segments"]) == 2

    card = _model_card(
        spec=spec,
        version="2026.07.24.1",
        data_origin="SIMULATED",
        dataset_snapshot_id="ds-1",
        validation_run_id="val-1",
        temporal=report,
        metrics=report.metrics,
        bounds=(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC)),
    )
    assert card.is_complete
    assert card.baseline == "temporal_training_mean"
    assert card.calibration_summary["temporal_holdout"] is True
    assert card.calibration_summary["holdout_rows"] == len(holdout)
    assert card.calibration_summary["evaluated_segment_count"] == 2
    assert card.calibration_summary["excluded_segment_count"] == 0
    assert card.calibration_summary["comparison"] == serialized_report["comparison"]
    serialized_card = json.loads(json.dumps(card.to_dict(), allow_nan=False))
    assert serialized_card["segment_metrics"] == serialized_report["segments"]


def test_temporal_validation_fails_closed_on_zero_denominator_overall_and_segment() -> None:
    spec = MODEL_SPECS["forecastops"]
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)

    def _zero_label_row(row: Any) -> Any:
        return replace(
            row,
            mapping={
                **dict(row.mapping),
                "labels": {**dict(row.mapping["labels"]), spec.label_name: 0.0},
            },
        )

    class ZeroEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(0.0 for _ in rows)

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            return tuple(-1.0 for _ in rows), tuple(1.0 for _ in rows)

    zero_holdout = tuple(_zero_label_row(row) for row in holdout)
    overall_zero_report = _validate_regression_temporally(
        spec,
        training,
        zero_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=ZeroEstimator(),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert not overall_zero_report.passed
    assert overall_zero_report.metrics["mae"] == 0.0
    assert overall_zero_report.metrics["wape"] is None
    assert overall_zero_report.metrics["normalized_mae"] is None
    assert overall_zero_report.baseline_metrics["wape"] is None
    assert overall_zero_report.baseline_metrics["normalized_mae"] is None
    assert overall_zero_report.evaluation_evidence["candidate"]["wape_available"] is False
    assert (
        overall_zero_report.evaluation_evidence["candidate"]["wape_unavailable_reason"]
        == "zero_actual_denominator"
    )
    assert overall_zero_report.comparison["wape_comparable"] is False
    assert overall_zero_report.comparison["wape_delta"] is None
    assert (
        overall_zero_report.comparison["wape_non_comparable_reason"]
        == "zero_actual_denominator"
    )
    assert any("zero actual denominator" in rule for rule in overall_zero_report.failed_rules)
    json.dumps(overall_zero_report.to_dict(), allow_nan=False)

    # Single zero-denominator segment alongside a positive-actual segment
    mixed_holdout = tuple(
        _zero_label_row(row) if row.segment_value == "store-2" else row
        for row in holdout
    )

    class MixedEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                0.0
                if row["store_id"] == "store-2"
                else float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return tuple(v - 10.0 for v in point), tuple(v + 10.0 for v in point)

    mixed_report = _validate_regression_temporally(
        spec,
        training,
        mixed_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=MixedEstimator(),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert not mixed_report.passed
    assert mixed_report.metrics["wape"] is not None
    by_seg = {seg["segment_value"]: seg for seg in mixed_report.segments}
    assert by_seg["store-1"]["comparison"]["wape_comparable"] is True
    assert by_seg["store-2"]["metrics"]["wape"] is None
    assert by_seg["store-2"]["baseline_metrics"]["wape"] is None
    assert by_seg["store-2"]["comparison"]["wape_comparable"] is False
    assert (
        by_seg["store-2"]["comparison"]["wape_non_comparable_reason"]
        == "zero_actual_denominator"
    )
    assert any(
        "store_id=store-2 normalized_mae is unavailable due to zero actual denominator"
        in rule
        for rule in mixed_report.failed_rules
    )


@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("no_method", "prediction_interval_unavailable"),
        ("returns_none", "prediction_interval_unavailable"),
        ("nan_bounds", "non_finite_interval_bounds"),
        ("inverted_bounds", "inverted_interval_bounds"),
    ),
)
def test_temporal_validation_marks_missing_or_invalid_intervals_unavailable(
    mode: str,
    expected_reason: str,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)

    class PointOnlyEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

    class IntervalEstimator(PointOnlyEstimator):
        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> Any:
            point = self.predict(rows)
            if mode == "returns_none":
                return None
            if mode == "nan_bounds":
                return (
                    (float("nan"), *tuple(v - 10.0 for v in point[1:])),
                    tuple(v + 10.0 for v in point),
                )
            return (
                tuple(v + 10.0 for v in point),
                tuple(v - 10.0 for v in point),
            )

    estimator = PointOnlyEstimator() if mode == "no_method" else IntervalEstimator()
    report = _validate_regression_temporally(
        spec,
        training,
        holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=estimator,
            resolved_algorithm="lightgbm_regressor",
        ),
    )
    assert not report.passed
    assert report.metrics["p80_coverage"] is None
    assert report.evaluation_evidence["candidate"]["interval_available"] is False
    assert (
        report.evaluation_evidence["candidate"]["interval_unavailable_reason"]
        == expected_reason
    )
    assert report.comparison["interval_coverage_comparable"] is False
    assert report.comparison["p80_coverage_delta"] is None
    assert any(
        "temporal p80_coverage is unavailable" in rule
        for rule in report.failed_rules
    )
    json.dumps(report.to_dict(), allow_nan=False)


def test_temporal_validation_rejects_empty_or_leaked_partitions_and_records_excluded_segments() -> None:
    spec = MODEL_SPECS["forecastops"]
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)

    class Estimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return tuple(v - 20.0 for v in point), tuple(v + 20.0 for v in point)

    trainer = lambda **_kwargs: SimpleNamespace(  # noqa: E731
        estimator=Estimator(),
        resolved_algorithm="lightgbm_quantile",
    )

    with pytest.raises(ModelReadyDataError, match="non-empty"):
        _validate_regression_temporally(spec, (), holdout, trainer=trainer)
    with pytest.raises(ModelReadyDataError, match="non-empty"):
        _validate_regression_temporally(spec, training, (), trainer=trainer)
    with pytest.raises(ModelReadyDataError, match="precede holdout cutoff"):
        _validate_regression_temporally(
            spec,
            (*training, holdout[0]),
            holdout[1:],
            trainer=trainer,
        )
    immature_pre_cutoff = tuple(
        row
        for row in prepared
        if row.temporal_value < min(row_h.temporal_value for row_h in holdout)
        and row.mapping["label_maturity_time"] > min(row_h.temporal_value for row_h in holdout)
    )
    assert immature_pre_cutoff
    with pytest.raises(ModelReadyDataError, match="not mature by holdout cutoff"):
        _validate_regression_temporally(
            spec,
            (*training, immature_pre_cutoff[0]),
            holdout,
            trainer=trainer,
        )

    store1_holdout = [row for row in holdout if row.segment_value == "store-1"]
    store2_holdout = [row for row in holdout if row.segment_value == "store-2"][:2]
    partial_holdout = tuple([*store1_holdout, *store2_holdout])
    report = _validate_regression_temporally(
        spec,
        training,
        partial_holdout,
        trainer=trainer,
    )
    assert report.passed
    assert [seg["segment_value"] for seg in report.segments] == ["store-1"]
    assert report.excluded_segments == (
        {
            "tenant_id": "tenant-1",
            "segment_name": "store_id",
            "segment_value": "store-2",
            "record_count": len(store2_holdout),
            "minimum_segment_rows": spec.minimum_segment_rows,
            "comparable": False,
            "reason": "insufficient_segment_rows",
        },
    )


def test_forecast_short_window_rejects_immature_training_labels_and_post_cutoff_revenue_is_isolated() -> None:
    spec = MODEL_SPECS["forecastops"]

    # 1. Short window (60 days -> cutoff day 26): all pre-cutoff training horizons mature after cutoff.
    short_prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(120)))
    with pytest.raises(ModelReadyDataError, match="immature row"):
        _temporal_split(short_prepared, holdout_fraction=0.20)

    # Single mature training row (below minimum 2) also fails closed.
    long_prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(240)))
    long_training, long_holdout = _temporal_split(long_prepared, holdout_fraction=0.20)
    with pytest.raises(ModelReadyDataError, match="non-empty"):
        _validate_regression_temporally(
            spec,
            long_training[:1],
            long_holdout,
            trainer=lambda **_kwargs: None,
        )

    # 2. Long window (120 days): mutating daily_net_revenue ONLY on/after holdout cutoff
    # must leave training labels and baseline predictions completely unchanged.
    cutoff_date = min(row.temporal_value for row in long_holdout).date()
    first_holdout_prediction_origin = min(
        row.mapping["prediction_origin_time"] for row in long_holdout
    )
    assert all(
        row.mapping["label_maturity_time"] <= min(row.temporal_value for row in long_holdout)
        and row.mapping["label_maturity_time"] <= first_holdout_prediction_origin
        for row in long_training
    )

    base_rows = _raw_forecast_rows(240)
    mutated_rows = [
        {
            **row,
            "daily_net_revenue": (
                float(row["daily_net_revenue"]) + 50_000.0
                if row["date"] >= cutoff_date
                else float(row["daily_net_revenue"])
            ),
        }
        for row in base_rows
    ]

    class MeanCapturingEstimator:
        def __init__(self, mean_label: float) -> None:
            self._mean = mean_label

        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(self._mean for _ in rows)

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            return tuple(self._mean - 10.0 for _ in rows), tuple(self._mean + 10.0 for _ in rows)

    captured_labels: list[list[float]] = []

    def capturing_trainer(*, labels: list[float], **_kwargs: Any) -> Any:
        captured_labels.append(list(labels))
        mean_val = sum(labels) / len(labels)
        return SimpleNamespace(
            estimator=MeanCapturingEstimator(mean_val),
            resolved_algorithm="lightgbm_quantile",
        )

    base_prepared = prepare_model_rows(spec, _loaded(base_rows))
    base_train, base_holdout = _temporal_split(base_prepared, holdout_fraction=0.20)
    base_report = _validate_regression_temporally(
        spec,
        base_train,
        base_holdout,
        trainer=capturing_trainer,
    )

    mutated_prepared = prepare_model_rows(spec, _loaded(mutated_rows))
    mutated_train, mutated_holdout = _temporal_split(mutated_prepared, holdout_fraction=0.20)
    mutated_report = _validate_regression_temporally(
        spec,
        mutated_train,
        mutated_holdout,
        trainer=capturing_trainer,
    )

    assert base_report.cutoff == mutated_report.cutoff
    assert captured_labels[0] == pytest.approx(captured_labels[1])
    assert base_report.evaluation_evidence["baseline"]["prediction_sum"] == pytest.approx(
        mutated_report.evaluation_evidence["baseline"]["prediction_sum"]
    )
    assert mutated_report.evaluation_evidence["actual_sum"] > base_report.evaluation_evidence["actual_sum"]


def _raw_liquidity_rows(
    *,
    zero_holdout_durations: bool = False,
    censored_holdout_segments: set[str] | None = None,
) -> list[dict[str, Any]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    for index in range(160):
        observed = start + timedelta(days=index // 2)
        store_id = str(index % 4 + 1)
        segment = "prime" if index % 2 == 0 else "secondary"
        sold = index % 3 != 0
        if censored_holdout_segments and index >= 120 and segment in censored_holdout_segments:
            sold = False
        duration = 0.0 if (zero_holdout_durations and index >= 120) else float(20 + (index % 15))
        snapshot_time = (
            observed - timedelta(microseconds=2)
            if (zero_holdout_durations and index >= 120)
            else observed
        )
        prediction_time = (
            observed - timedelta(microseconds=1)
            if (zero_holdout_durations and index >= 120)
            else observed + timedelta(microseconds=1)
        )
        rows.append(
            {
                "view_name": "avm_liquidity_training_view",
                "view_version": "avm-liquidity-training-view-v1",
                "entity_id": store_id,
                "tenant_id": "1",
                "store_id": store_id,
                "market_segment": segment,
                "observation_date": observed.date(),
                "feature_snapshot_time": snapshot_time,
                "prediction_origin_time": prediction_time,
                "source_snapshot_ids": [f"deal-snapshot-{index:04d}"],
                "data_quality_score": 1.0,
                "confidence": 1.0,
                "is_training_eligible": True,
                "outcome_id": f"outcome-{index:04d}",
                "valuation_id": f"val-{index:04d}",
                "sold": sold,
                "settlement_price": 1_000_000.0 if sold else None,
                "settlement_date": (observed + timedelta(days=int(duration))).date() if sold else None,
                "duration_days": duration,
                "no_deal_reason_code": None if sold else "PRICE_GAP",
                "deal_terms": {"currency": "TWD"},
                "source_authority": "official_dealroom",
                "rent_per_ping": 2500.0 + index,
                "area_ping": 30.0 + (index % 10),
                "frontage_m": 6.0,
                "price_to_gm": 12.0,
                "listing_age_days": 15.0 + (index % 20),
            }
        )
    return rows


@pytest.mark.parametrize("late_times", ("none", "snapshot_and_prediction", "prediction"))
def test_survival_temporal_validation_and_training_preserve_normalized_mae_semantics(
    monkeypatch: pytest.MonkeyPatch,
    late_times: str,
) -> None:
    spec = MODEL_SPECS["avm-liquidity"]
    captured_fits: list[list[Any]] = []

    class FakeSurvivalAdapter:
        def __init__(self, *, model_version: str = "avm-liquidity-coxph-v1", **_kwargs: Any) -> None:
            self.model_version = model_version
            self.training_metadata = {"sample_count": 0, "event_count": 0}
            self._mean_duration = 0.0

        def fit(self, records: Any) -> Any:
            items = list(records)
            captured_fits.append(items)
            self._mean_duration = sum(r.duration_days for r in items) / len(items)
            self.training_metadata = {
                "sample_count": len(items),
                "event_count": sum(1 for r in items if r.sold),
            }
            return self

        def predict(self, features: dict[str, float]) -> Any:
            expected = max(1.0, self._mean_duration - 2.0)
            return SimpleNamespace(expected_days=expected)

        def serialize_artifact(self) -> str:
            return json.dumps({"model_version": self.model_version})

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        FakeSurvivalAdapter,
    )

    rows = _raw_liquidity_rows()
    if late_times != "none":
        # Reviewer reproduction: an old, mature outcome with March 7 features
        # must not train a temporal model evaluated from March 6.
        rows[1]["prediction_origin_time"] = rows[130]["prediction_origin_time"]
        if late_times == "snapshot_and_prediction":
            rows[1]["feature_snapshot_time"] = rows[130]["feature_snapshot_time"]
    loaded = LoadedModelReadyRows(
        rows=tuple(rows),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            1000,
        ),
        query_sha256="b" * 64,
        as_of_time=datetime(2026, 8, 1, tzinfo=UTC),
    )
    prepared = prepare_model_rows(spec, loaded)
    training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)
    cutoff = min(row.temporal_value for row in holdout)
    pre_cutoff_count = sum(1 for row in prepared if row.temporal_value < cutoff)
    if late_times != "none":
        assert all(row.deal_outcome.outcome_id != "outcome-0001" for row in training)
    assert len(training) == (75 if late_times == "none" else 74)
    assert len(training) < pre_cutoff_count
    assert all(row.deal_outcome.outcome_id != "outcome-0127" for row in training)
    assert all(
        row.label_maturity_time is not None and row.label_maturity_time <= cutoff
        for row in training
    )
    assert all(
        row.deal_outcome.settlement_date < cutoff.date()
        for row in training
        if row.deal_outcome is not None and row.deal_outcome.sold
    )

    report = _validate_survival_temporally(spec, training, holdout)
    assert report.passed
    assert (
        report.evaluation_evidence["max_training_label_maturity_time"]
        <= report.evaluation_evidence["training_label_maturity_cutoff"]
    )
    assert report.metrics["observed_event_rate"] > 0.0
    assert report.metrics["p80_coverage"] is None
    assert (
        report.evaluation_evidence["candidate"]["interval_unavailable_reason"]
        == "survival_prediction_interval_unavailable"
    )
    assert report.baseline_metrics["p80_coverage"] is None
    assert {seg["segment_value"] for seg in report.segments} == {"prime", "secondary"}
    for segment in report.segments:
        assert segment["baseline_metrics"]["mae"] >= 0.0
        assert segment["baseline_metrics"]["p80_coverage"] is None
        assert segment["comparison"]["wape_comparable"] is True
        assert segment["comparison"]["interval_coverage_comparable"] is False

    # End-to-end survival candidate training + validation + backtest + ModelCard
    repository = InMemoryLearningHubRepository()
    service = LearningHubService(repository=repository)
    policy = default_model_performance_drift_policy("tenant-modeling")
    application = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: loaded),
        service=service,
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", FakeGcsTransport()),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=policy,
    )
    train_result = application.train(
        spec=spec,
        version="2026.07.24.1",
        bounds=loaded.bounds,
        data_origin="simulated",
    )
    assert train_result.temporal_validation.passed
    # The temporal candidate and baseline use exactly the same eligible rows;
    # the later full-snapshot candidate fit is intentionally a different fit.
    assert len(captured_fits) == 3
    expected_training_ids = [row.deal_outcome.valuation_id for row in training]
    assert [item.valuation_id for item in captured_fits[0]] == expected_training_ids
    assert [item.valuation_id for item in captured_fits[1]] == expected_training_ids
    assert len(captured_fits[2]) == len(prepared)
    assert train_result.temporal_validation.evaluation_evidence["baseline"][
        "prediction_sum"
    ] == pytest.approx(
        sum(item.duration_days for item in captured_fits[1]) / len(training) * len(holdout)
    )
    registered_version = repository.get_model_version(spec.model_name, "2026.07.24.1")
    assert registered_version is not None
    assert all(isinstance(val, float) for val in registered_version.metrics.values())
    assert "p80_coverage" not in registered_version.metrics
    assert "normalized_mae" in registered_version.metrics
    registered_card = repository.get_model_card(spec.model_name, "2026.07.24.1")
    assert registered_card is not None
    assert registered_card.is_complete
    assert len(registered_card.segment_metrics) == 2
    serialized_report = json.loads(json.dumps(train_result.temporal_validation.to_dict()))
    assert registered_card.calibration_summary["training_rows"] == len(training)
    assert registered_card.calibration_summary["evaluation_evidence"] == serialized_report["evaluation_evidence"]
    assert list(registered_card.segment_metrics) == serialized_report["segments"]

    # Survival zero-denominator fails closed
    zero_loaded = replace(loaded, rows=tuple(_raw_liquidity_rows(zero_holdout_durations=True)))
    zero_prepared = prepare_model_rows(spec, zero_loaded)
    z_train, z_holdout = _temporal_split(zero_prepared, holdout_fraction=spec.holdout_fraction)
    zero_report = _validate_survival_temporally(spec, z_train, z_holdout)
    assert not zero_report.passed
    assert zero_report.metrics["normalized_mae"] is None
    assert any("zero actual denominator" in rule for rule in zero_report.failed_rules)

    # Mixed survival segments: secondary has positive durations but 0 observed events,
    # prime has observed events. Approval gate (overall event rate + normalized_mae)
    # still passes, while secondary suppresses deltas and marks no_observed_events.
    mixed_loaded = replace(
        loaded,
        rows=tuple(_raw_liquidity_rows(censored_holdout_segments={"secondary"})),
    )
    mixed_prepared = prepare_model_rows(spec, mixed_loaded)
    m_train, m_holdout = _temporal_split(mixed_prepared, holdout_fraction=spec.holdout_fraction)
    mixed_report = _validate_survival_temporally(spec, m_train, m_holdout)
    assert mixed_report.passed
    assert mixed_report.metrics["observed_event_rate"] > 0.0
    assert mixed_report.evaluation_evidence["observed_events_available"] is True
    assert mixed_report.evaluation_evidence["observed_event_count"] > 0
    assert mixed_report.comparison["point_metrics_comparable"] is True
    assert mixed_report.comparison["wape_comparable"] is True
    assert mixed_report.comparison["mae_delta"] is not None

    by_segment = {seg["segment_value"]: seg for seg in mixed_report.segments}
    assert by_segment["prime"]["metrics"]["observed_event_rate"] > 0.0
    assert by_segment["prime"]["evidence"]["observed_events_available"] is True
    assert by_segment["prime"]["comparison"]["point_metrics_comparable"] is True
    assert by_segment["prime"]["comparison"]["wape_comparable"] is True
    assert by_segment["prime"]["comparison"]["mae_delta"] is not None

    sec_seg = by_segment["secondary"]
    assert isinstance(sec_seg["metrics"]["normalized_mae"], float)
    assert sec_seg["metrics"]["observed_event_rate"] == 0.0
    assert sec_seg["evidence"]["observed_event_count"] == 0
    assert sec_seg["evidence"]["observed_events_available"] is False
    assert sec_seg["evidence"]["observed_events_unavailable_reason"] == "no_observed_events"
    assert sec_seg["comparison"]["point_metrics_comparable"] is False
    assert sec_seg["comparison"]["point_metrics_non_comparable_reason"] == "no_observed_events"
    assert sec_seg["comparison"]["wape_comparable"] is False
    assert sec_seg["comparison"]["wape_non_comparable_reason"] == "no_observed_events"
    assert sec_seg["comparison"]["mae_delta"] is None
    assert sec_seg["comparison"]["wape_delta"] is None
    assert sec_seg["comparison"]["bias_delta"] is None
    assert sec_seg["comparison"]["p80_coverage_delta"] is None
    assert "no_observed_events" in sec_seg["comparison"]["interval_coverage_non_comparable_reason"]

    mixed_repo = InMemoryLearningHubRepository()
    mixed_service = LearningHubService(repository=mixed_repo)
    mixed_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: mixed_loaded),
        service=mixed_service,
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", FakeGcsTransport()),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=policy,
    )
    mixed_result = mixed_app.train(
        spec=spec,
        version="2026.07.24.2",
        bounds=mixed_loaded.bounds,
        data_origin="simulated",
    )
    mixed_report_json = json.loads(
        json.dumps(mixed_result.temporal_validation.to_dict(), allow_nan=False)
    )
    mixed_card = mixed_repo.get_model_card(spec.model_name, "2026.07.24.2")
    assert mixed_card is not None
    mixed_card_json = json.loads(json.dumps(mixed_card.to_dict(), allow_nan=False))
    assert mixed_card_json["segment_metrics"] == mixed_report_json["segments"]
    sec_card_seg = next(
        seg for seg in mixed_card_json["segment_metrics"] if seg["segment_value"] == "secondary"
    )
    assert sec_card_seg["comparison"]["wape_comparable"] is False
    assert sec_card_seg["comparison"]["mae_delta"] is None
    assert sec_card_seg["comparison"]["wape_delta"] is None
    assert sec_card_seg["comparison"]["bias_delta"] is None

    # All-no-events survival holdout: fails closed and marks overall + every segment
    # as non-comparable with no_observed_events and suppressed deltas.
    no_event_loaded = replace(
        loaded,
        rows=tuple(_raw_liquidity_rows(censored_holdout_segments={"prime", "secondary"})),
    )
    no_event_prepared = prepare_model_rows(spec, no_event_loaded)
    ne_train, ne_holdout = _temporal_split(no_event_prepared, holdout_fraction=spec.holdout_fraction)
    no_event_report = _validate_survival_temporally(spec, ne_train, ne_holdout)
    assert not no_event_report.passed
    assert "temporal holdout has no observed survival events" in no_event_report.failed_rules
    assert isinstance(no_event_report.metrics["normalized_mae"], float)
    assert no_event_report.metrics["observed_event_rate"] == 0.0
    assert no_event_report.evaluation_evidence["observed_event_count"] == 0
    assert no_event_report.evaluation_evidence["observed_events_available"] is False
    assert no_event_report.evaluation_evidence["observed_events_unavailable_reason"] == "no_observed_events"
    assert no_event_report.comparison["point_metrics_comparable"] is False
    assert no_event_report.comparison["point_metrics_non_comparable_reason"] == "no_observed_events"
    assert no_event_report.comparison["wape_comparable"] is False
    assert no_event_report.comparison["wape_non_comparable_reason"] == "no_observed_events"
    assert no_event_report.comparison["mae_delta"] is None
    assert no_event_report.comparison["wape_delta"] is None
    assert no_event_report.comparison["bias_delta"] is None
    assert no_event_report.comparison["p80_coverage_delta"] is None
    for seg in no_event_report.segments:
        assert seg["evidence"]["observed_events_available"] is False
        assert seg["evidence"]["observed_events_unavailable_reason"] == "no_observed_events"
        assert seg["comparison"]["wape_comparable"] is False
        assert seg["comparison"]["wape_non_comparable_reason"] == "no_observed_events"
        assert seg["comparison"]["mae_delta"] is None
        assert seg["comparison"]["wape_delta"] is None
        assert seg["comparison"]["bias_delta"] is None
    serialized_ne_report = json.loads(json.dumps(no_event_report.to_dict(), allow_nan=False))
    ne_card = _model_card(
        spec=spec,
        version="2026.07.24.3",
        data_origin="SIMULATED",
        dataset_snapshot_id="ds-ne",
        validation_run_id="val-ne",
        temporal=no_event_report,
        metrics=no_event_report.metrics,
        bounds=(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC)),
    )
    serialized_ne_card = json.loads(json.dumps(ne_card.to_dict(), allow_nan=False))
    assert serialized_ne_card["calibration_summary"]["comparison"] == serialized_ne_report["comparison"]
    assert serialized_ne_card["segment_metrics"] == serialized_ne_report["segments"]


@pytest.mark.parametrize("model_key", ("forecastops", "avm-liquidity"))
@pytest.mark.parametrize("late_times", ("snapshot_and_prediction", "prediction"))
@pytest.mark.parametrize("early_holdout_prediction", (False, True))
def test_temporal_row_availability_is_shared_by_split_and_direct_validation(
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
    late_times: str,
    early_holdout_prediction: bool,
) -> None:
    spec = MODEL_SPECS[model_key]
    loaded = _loaded(_raw_forecast_rows(240)) if model_key == "forecastops" else replace(
        _loaded(_raw_liquidity_rows()), relation=spec.relation
    )
    prepared = prepare_model_rows(spec, loaded)
    training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)
    if early_holdout_prediction:
        # The first prediction, not just observation_date, bounds availability.
        holdout = tuple(
            replace(row, mapping={
                **row.mapping,
                "feature_snapshot_time": row.mapping["feature_snapshot_time"] - timedelta(days=2),
                "prediction_origin_time": row.mapping["prediction_origin_time"] - timedelta(days=2),
            })
            for row in holdout
        )
        by_id = {row.mapping["entity_id"]: row for row in holdout}
        prepared = tuple(by_id.get(row.mapping["entity_id"], row) for row in prepared)
        training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)
    boundary = min(
        min(row.temporal_value for row in holdout),
        min(row.mapping["prediction_origin_time"] for row in holdout),
    )
    original = training[1]

    def delayed(row: Any) -> Any:
        mapping = {**row.mapping, "prediction_origin_time": boundary + timedelta(days=1)}
        if late_times == "snapshot_and_prediction":
            mapping["feature_snapshot_time"] = boundary + timedelta(hours=1)
        return replace(row, mapping=mapping)

    late_row = delayed(original)
    assert late_row.label_maturity_time <= boundary
    assert late_row.mapping["feature_snapshot_time"] < late_row.mapping["prediction_origin_time"]
    changed = tuple(late_row if row is original else row for row in prepared)
    filtered, unchanged_holdout = _temporal_split(changed, holdout_fraction=spec.holdout_fraction)
    assert unchanged_holdout == holdout
    assert filtered == tuple(row for row in training if row is not original)

    def unexpected_fit(**_kwargs: Any) -> Any:
        pytest.fail("direct validation fitted a model before checking row availability")

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter", unexpected_fit
    )
    with pytest.raises(ModelReadyDataError, match="features/predictions are not available"):
        if model_key == "forecastops":
            _validate_regression_temporally(
                spec, (*filtered, late_row), holdout, trainer=unexpected_fit
            )
        else:
            _validate_survival_temporally(spec, (*filtered, late_row), holdout)

    # Excluding unavailable rows must not silently fit an undersized partition.
    training_ids = {row.mapping["entity_id"] for row in training[1:]}
    undersized = tuple(
        delayed(row) if row.mapping["entity_id"] in training_ids else row
        for row in prepared
    )
    with pytest.raises(ModelReadyDataError, match="1 available row"):
        _temporal_split(undersized, holdout_fraction=spec.holdout_fraction)

    if model_key == "avm-liquidity" and not early_holdout_prediction:
        # Exercise the same rejection through train(), before artifacts/registry writes.
        raw_rows = _raw_liquidity_rows()
        delayed_outcomes = {row.deal_outcome.outcome_id for row in training[1:]}
        for raw in raw_rows:
            if raw["outcome_id"] in delayed_outcomes:
                raw["prediction_origin_time"] = boundary + timedelta(days=1)
                if late_times == "snapshot_and_prediction":
                    raw["feature_snapshot_time"] = boundary + timedelta(hours=1)
        transport = FakeGcsTransport()
        app = BoundedModelTrainingRelease(
            source=SimpleNamespace(load=lambda _s, _b: replace(loaded, rows=tuple(raw_rows))),
            service=LearningHubService(repository=InMemoryLearningHubRepository()),
            artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", transport),
            git_sha="abc1234",
            actor="ml-training-operator",
            decision_policy=default_model_performance_drift_policy("tenant-modeling"),
        )
        with pytest.raises(ModelReadyDataError, match="1 available row"):
            app.train(spec=spec, version="2026.07.24.4", bounds=loaded.bounds, data_origin="simulated")
        assert not transport.objects


def test_temporal_holdout_availability_rejects_future_as_of_and_known_survival_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = MODEL_SPECS["avm-liquidity"]
    as_of_time = datetime(2026, 8, 1, tzinfo=UTC)
    base_rows = _raw_liquidity_rows()
    loaded = LoadedModelReadyRows(
        rows=tuple(base_rows),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            1000,
        ),
        query_sha256="b" * 64,
        as_of_time=as_of_time,
    )

    class PassSurvivalAdapter:
        def __init__(self, *, model_version: str = "avm-liquidity-coxph-v1", **_kwargs: Any) -> None:
            self.model_version = model_version
            self._mean_duration = 0.0

        def fit(self, records: Any) -> Any:
            items = list(records)
            self._mean_duration = sum(r.duration_days for r in items) / len(items)
            return self

        def predict(self, _features: dict[str, float]) -> Any:
            return SimpleNamespace(expected_days=max(1.0, self._mean_duration - 2.0))

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        PassSurvivalAdapter,
    )

    # 1. Control: normal holdout survival rows prepare, split, and validate cleanly.
    prepared = prepare_model_rows(spec, loaded)
    training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)
    assert len(training) == 75
    assert len(holdout) == 32
    control_report = _validate_survival_temporally(spec, training, holdout)
    assert control_report.passed
    assert {
        seg["segment_value"]: seg["record_count"] for seg in control_report.segments
    } == {"prime": 16, "secondary": 16}
    assert all(seg["comparison"]["wape_comparable"] is True for seg in control_report.segments)

    def unexpected_fit(**_kwargs: Any) -> Any:
        pytest.fail("validation fitted a model before rejecting invalid holdout row")

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        unexpected_fit,
    )

    target_index = next(
        idx for idx, row in enumerate(holdout) if row.deal_outcome.outcome_id == "outcome-0130"
    )
    target_row = holdout[target_index]
    assert base_rows[130]["outcome_id"] == "outcome-0130"
    assert base_rows[130]["observation_date"].isoformat() == "2026-03-07"
    assert base_rows[130]["settlement_date"].isoformat() == "2026-04-06"

    def _mutate_prepared_row(
        row: Any,
        *,
        snapshot_time: datetime | None = None,
        prediction_time: datetime,
    ) -> Any:
        mapping = dict(row.mapping)
        if snapshot_time is not None:
            mapping["feature_snapshot_time"] = snapshot_time
        mapping["prediction_origin_time"] = prediction_time
        return replace(row, mapping=mapping)

    # 2. Counterexample 1: rows[130] snapshot 2026-08-02, prediction 2026-08-02 + 1us > as_of 2026-08-01.
    future_snapshot = datetime(2026, 8, 2, 0, 0, 0, tzinfo=UTC)
    future_prediction = future_snapshot + timedelta(microseconds=1)
    future_raw_rows = [dict(r) for r in base_rows]
    future_raw_rows[130]["feature_snapshot_time"] = future_snapshot
    future_raw_rows[130]["prediction_origin_time"] = future_prediction
    future_loaded = replace(loaded, rows=tuple(future_raw_rows))

    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        prepare_model_rows(spec, future_loaded)

    future_prepared = tuple(
        _mutate_prepared_row(
            row,
            snapshot_time=future_snapshot,
            prediction_time=future_prediction,
        )
        if row is target_row
        else row
        for row in prepared
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _temporal_split(future_prepared, holdout_fraction=spec.holdout_fraction)

    future_holdout = tuple(
        _mutate_prepared_row(
            row,
            snapshot_time=future_snapshot,
            prediction_time=future_prediction,
        )
        if idx == target_index
        else row
        for idx, row in enumerate(holdout)
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _validate_survival_temporally(spec, training, future_holdout)

    future_transport = FakeGcsTransport()
    future_repo = InMemoryLearningHubRepository()
    future_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: future_loaded),
        service=LearningHubService(repository=future_repo),
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", future_transport),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy("tenant-modeling"),
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        future_app.train(spec=spec, version="2026.07.24.5", bounds=loaded.bounds, data_origin="simulated")
    assert not future_transport.objects
    assert future_repo.get_model_version(spec.model_name, "2026.07.24.5") is None
    assert future_repo.get_model_card(spec.model_name, "2026.07.24.5") is None

    # 3. Counterexample 2: rows[130] snapshot/prediction on or after 2026-04-06 settlement within as_of_time.
    for snap_dt, pred_dt in (
        (
            datetime(2026, 4, 7, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 4, 7, 0, 0, 0, 1, tzinfo=UTC),
        ),
        (
            datetime(2026, 4, 6, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 4, 6, 0, 0, 0, 1, tzinfo=UTC),
        ),
        (
            None,
            datetime(2026, 4, 7, 0, 0, 0, 1, tzinfo=UTC),
        ),
    ):
        known_raw_rows = [dict(r) for r in base_rows]
        if snap_dt is not None:
            known_raw_rows[130]["feature_snapshot_time"] = snap_dt
        known_raw_rows[130]["prediction_origin_time"] = pred_dt
        known_loaded = replace(loaded, rows=tuple(known_raw_rows))
        known_prepared = prepare_model_rows(spec, known_loaded)

        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            _temporal_split(known_prepared, holdout_fraction=spec.holdout_fraction)

        known_holdout = tuple(
            _mutate_prepared_row(
                row,
                snapshot_time=snap_dt,
                prediction_time=pred_dt,
            )
            if idx == target_index
            else row
            for idx, row in enumerate(holdout)
        )
        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            _validate_survival_temporally(spec, training, known_holdout)

        known_transport = FakeGcsTransport()
        known_repo = InMemoryLearningHubRepository()
        known_app = BoundedModelTrainingRelease(
            source=SimpleNamespace(
                inventory=lambda _s: None,
                load=lambda _s, _b, loaded_rows=known_loaded: loaded_rows,
            ),
            service=LearningHubService(repository=known_repo),
            artifact_store=GcsArtifactStore(
                "gs://oday-model-artifacts/production",
                known_transport,
            ),
            git_sha="abc1234",
            actor="ml-training-operator",
            decision_policy=default_model_performance_drift_policy("tenant-modeling"),
        )
        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            known_app.train(spec=spec, version="2026.07.24.6", bounds=loaded.bounds, data_origin="simulated")
        assert not known_transport.objects
        assert known_repo.get_model_version(spec.model_name, "2026.07.24.6") is None
        assert known_repo.get_model_card(spec.model_name, "2026.07.24.6") is None

    # 4. Non-Forecast (sitescore) and Forecast (forecastops) holdout availability regressions.
    sitescore_spec = MODEL_SPECS["sitescore"]
    ss_start = datetime(2026, 1, 1, tzinfo=UTC)
    ss_rows = []
    for index in range(300):
        opened = ss_start + timedelta(days=index // 2)
        fmt = "flagship" if index % 2 == 0 else "express"
        prior_rev = 500_000.0 + index * 1000.0
        ss_rows.append(
            {
                "view_name": "candidate_site_view",
                "view_version": "candidate-site-view-v2",
                "entity_id": f"site-{index:04d}",
                "tenant_id": "tenant-1",
                "store_id": f"site-{index:04d}",
                "h3_index": "894ba06299fffff",
                "target_format_code": fmt,
                "opened_on": opened.date(),
                "feature_snapshot_time": opened - timedelta(days=1),
                "prediction_origin_time": opened,
                "label_maturity_time": opened + timedelta(days=90),
                "source_snapshot_ids": [f"site-snap-{index:04d}"],
                "data_quality_score": 1.0,
                "confidence": 0.95,
                "is_training_eligible": True,
                "latitude": 25.033,
                "longitude": 121.565,
                "geocode_confidence": 0.95,
                "prior_90d_cell_net_revenue": prior_rev,
                "prior_90d_cell_transaction_count": 1000 + index,
                "prior_90d_cell_store_count": 3,
                "realized_90d_net_revenue": prior_rev * 1.05,
            }
        )
    ss_as_of = datetime(2026, 10, 1, tzinfo=UTC)
    ss_loaded = LoadedModelReadyRows(
        rows=tuple(ss_rows),
        relation=sitescore_spec.relation,
        bounds=DataBounds(ss_start, datetime(2026, 7, 1, tzinfo=UTC), 1000),
        query_sha256="c" * 64,
        as_of_time=ss_as_of,
    )
    ss_prepared = prepare_model_rows(sitescore_spec, ss_loaded)
    ss_train, ss_holdout = _temporal_split(
        ss_prepared, holdout_fraction=sitescore_spec.holdout_fraction
    )

    ss_future_snap = ss_as_of + timedelta(days=1)
    ss_future_pred = ss_future_snap + timedelta(microseconds=1)
    ss_future_raw = [dict(r) for r in ss_rows]
    ss_future_raw[-1]["feature_snapshot_time"] = ss_future_snap
    ss_future_raw[-1]["prediction_origin_time"] = ss_future_pred
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        prepare_model_rows(sitescore_spec, replace(ss_loaded, rows=tuple(ss_future_raw)))

    ss_target = ss_holdout[-1]
    ss_mutated_prepared = tuple(
        _mutate_prepared_row(row, snapshot_time=ss_future_snap, prediction_time=ss_future_pred)
        if row is ss_target
        else row
        for row in ss_prepared
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _temporal_split(ss_mutated_prepared, holdout_fraction=sitescore_spec.holdout_fraction)
    ss_mutated_holdout = (
        *ss_holdout[:-1],
        _mutate_prepared_row(
            ss_target, snapshot_time=ss_future_snap, prediction_time=ss_future_pred
        ),
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _validate_regression_temporally(
            sitescore_spec, ss_train, ss_mutated_holdout, trainer=unexpected_fit
        )

    fc_spec = MODEL_SPECS["forecastops"]
    fc_rows = _raw_forecast_rows(240)
    fc_loaded = _loaded(fc_rows)
    fc_prepared = prepare_model_rows(fc_spec, fc_loaded)
    fc_train, fc_holdout = _temporal_split(fc_prepared, holdout_fraction=fc_spec.holdout_fraction)

    fc_target = fc_holdout[-1]
    fc_future_snap = fc_loaded.as_of_time + timedelta(days=1)
    fc_future_pred = fc_future_snap + timedelta(microseconds=1)
    fc_future_raw = [dict(r) for r in fc_rows]
    fc_origin_row = next(
        r
        for r in fc_future_raw
        if r["date"] == fc_target.temporal_value.date()
        and r["store_id"] == fc_target.segment_value
    )
    fc_origin_row["feature_snapshot_time"] = fc_future_snap
    fc_origin_row["prediction_origin_time"] = fc_future_pred
    with pytest.raises(
        ModelReadyDataError,
        match=r"(training as_of_time|horizon label maturity cannot precede prediction origin)",
    ):
        prepare_model_rows(fc_spec, replace(fc_loaded, rows=tuple(fc_future_raw)))
    fc_mutated_prepared = tuple(
        _mutate_prepared_row(row, snapshot_time=fc_future_snap, prediction_time=fc_future_pred)
        if row is fc_target
        else row
        for row in fc_prepared
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _temporal_split(fc_mutated_prepared, holdout_fraction=fc_spec.holdout_fraction)
    fc_mutated_holdout = (
        *fc_holdout[:-1],
        _mutate_prepared_row(
            fc_target, snapshot_time=fc_future_snap, prediction_time=fc_future_pred
        ),
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        _validate_regression_temporally(
            fc_spec, fc_train, fc_mutated_holdout, trainer=unexpected_fit
        )

    fc_mature_pred = fc_target.label_maturity_time + timedelta(microseconds=1)
    fc_known_holdout = (
        *fc_holdout[:-1],
        _mutate_prepared_row(fc_target, prediction_time=fc_mature_pred),
    )
    with pytest.raises(ModelReadyDataError, match="horizon label is already mature"):
        _validate_regression_temporally(
            fc_spec, fc_train, fc_known_holdout, trainer=unexpected_fit
        )


def test_holdout_maturity_and_survival_settlement_boundaries_reject_known_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_fit(**_kwargs: Any) -> Any:
        pytest.fail("validation fitted a model before rejecting invalid holdout row")

    # 1. Forecast holdout equality boundary (prediction_origin_time == label_maturity_time)
    #    must fail across split, direct validation, and train() before fitting or writes;
    #    1 microsecond earlier passes and registers a complete ModelCard.
    fc_spec = MODEL_SPECS["forecastops"]
    base_fc_rows = _raw_forecast_rows(200)
    assert base_fc_rows[145]["store_id"] == "store-2"
    assert base_fc_rows[145]["date"].isoformat() == "2026-03-14"

    mature_at = datetime(2026, 4, 11, 0, 0, 0, tzinfo=UTC)
    equal_fc_rows = [dict(r) for r in base_fc_rows]
    equal_fc_rows[145]["feature_snapshot_time"] = mature_at - timedelta(microseconds=1)
    equal_fc_rows[145]["prediction_origin_time"] = mature_at
    equal_fc_loaded = _loaded(equal_fc_rows)
    equal_fc_prepared = prepare_model_rows(fc_spec, equal_fc_loaded)

    with pytest.raises(ModelReadyDataError, match="horizon label is already mature"):
        _temporal_split(equal_fc_prepared, holdout_fraction=fc_spec.holdout_fraction)

    base_fc_prepared = prepare_model_rows(fc_spec, _loaded(base_fc_rows))
    base_fc_train, base_fc_holdout = _temporal_split(
        base_fc_prepared, holdout_fraction=fc_spec.holdout_fraction
    )
    equal_fc_holdout = tuple(
        replace(
            row,
            mapping={
                **dict(row.mapping),
                "feature_snapshot_time": mature_at - timedelta(microseconds=1),
                "prediction_origin_time": mature_at,
            },
        )
        if row.segment_value == "store-2" and row.temporal_value.date().isoformat() == "2026-03-14"
        else row
        for row in base_fc_holdout
    )
    with pytest.raises(ModelReadyDataError, match="horizon label is already mature"):
        _validate_regression_temporally(
            fc_spec, base_fc_train, equal_fc_holdout, trainer=unexpected_fit
        )

    fc_policy = DecisionPolicy(
        policy_version_id="test-forecast-boundary-policy-v1:tenant-1",
        policy_label="test-forecast-boundary-policy-v1",
        policy_id="test-forecast-boundary-policy",
        policy_version="1.0.0",
        policy_kind=MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
        tenant_id="tenant-1",
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        parameters={
            "metric_thresholds_by_model": {
                fc_spec.model_name: {
                    "normalized_mae": {"max_value": 2.0, "higher_is_better": False},
                    "p80_coverage": {"min_value": 0.0, "higher_is_better": True},
                }
            }
        },
        declared_inputs=("metrics", "baseline_metrics"),
        change_reason="Integration test forecast holdout boundary",
        approved_by="test-owner",
        owner_role="model-risk-owner",
    )
    relaxed_fc_spec = replace(fc_spec, max_normalized_mae=2.0, min_p80_coverage=0.0)

    fc_fail_transport = FakeGcsTransport()
    fc_fail_repo = InMemoryLearningHubRepository()
    fc_fail_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: equal_fc_loaded),
        service=LearningHubService(repository=fc_fail_repo),
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", fc_fail_transport),
        git_sha="abc1234",
        actor="ml-training-operator",
        regression_trainer=unexpected_fit,
        decision_policy=fc_policy,
    )
    with pytest.raises(ModelReadyDataError, match="horizon label is already mature"):
        fc_fail_app.train(spec=relaxed_fc_spec, version="2026.07.24.7", bounds=equal_fc_loaded.bounds, data_origin="simulated")
    assert not fc_fail_transport.objects
    assert fc_fail_repo.get_model_version(fc_spec.model_name, "2026.07.24.7") is None
    assert fc_fail_repo.get_model_card(fc_spec.model_name, "2026.07.24.7") is None

    # Valid strict boundary: prediction_origin_time 1us before maturity_time.
    strict_fc_rows = [dict(r) for r in base_fc_rows]
    strict_fc_rows[145]["feature_snapshot_time"] = mature_at - timedelta(microseconds=2)
    strict_fc_rows[145]["prediction_origin_time"] = mature_at - timedelta(microseconds=1)
    strict_fc_loaded = _loaded(strict_fc_rows)
    strict_fc_prepared = prepare_model_rows(fc_spec, strict_fc_loaded)
    strict_fc_train, strict_fc_holdout = _temporal_split(
        strict_fc_prepared, holdout_fraction=fc_spec.holdout_fraction
    )
    assert len(strict_fc_train) == 68
    assert len(strict_fc_holdout) == 30

    class OffsetForecastEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"]) + 15.0
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return (
                tuple(value - 20.0 for value in point),
                tuple(value + 20.0 for value in point),
            )

    strict_fc_report = _validate_regression_temporally(
        fc_spec,
        strict_fc_train,
        strict_fc_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=OffsetForecastEstimator(),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert strict_fc_report.passed
    assert strict_fc_report.comparison["wape_comparable"] is True
    assert all(seg["comparison"]["wape_comparable"] is True for seg in strict_fc_report.segments)

    pytest.importorskip("lightgbm")
    fc_pass_transport = FakeGcsTransport()
    fc_pass_repo = InMemoryLearningHubRepository()
    fc_pass_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: strict_fc_loaded),
        service=LearningHubService(repository=fc_pass_repo),
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", fc_pass_transport),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=fc_policy,
    )
    fc_pass_result = fc_pass_app.train(
        spec=relaxed_fc_spec,
        version="2026.07.24.8",
        bounds=strict_fc_loaded.bounds,
        data_origin="simulated",
    )
    assert fc_pass_result.temporal_validation.passed
    fc_card = fc_pass_repo.get_model_card(fc_spec.model_name, "2026.07.24.8")
    assert fc_card is not None
    assert fc_card.is_complete
    assert fc_card.to_dict()["segment_metrics"] == (
        fc_pass_result.temporal_validation.to_dict()["segments"]
    )

    # 2. Survival same-day/earlier canonical settlement_date rejection & strict boundary.
    sv_spec = MODEL_SPECS["avm-liquidity"]
    base_sv_rows = _raw_liquidity_rows()
    assert base_sv_rows[130]["outcome_id"] == "outcome-0130"
    assert base_sv_rows[130]["observation_date"].isoformat() == "2026-03-07"
    assert base_sv_rows[130]["duration_days"] == 30.0
    assert base_sv_rows[130]["settlement_date"].isoformat() == "2026-04-06"
    sv_loaded = LoadedModelReadyRows(
        rows=tuple(base_sv_rows),
        relation=sv_spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            1000,
        ),
        query_sha256="b" * 64,
        as_of_time=datetime(2026, 8, 1, tzinfo=UTC),
    )
    sv_prepared = prepare_model_rows(sv_spec, sv_loaded)
    sv_train, sv_holdout = _temporal_split(sv_prepared, holdout_fraction=sv_spec.holdout_fraction)
    sv_target_index = next(
        idx for idx, row in enumerate(sv_holdout) if row.deal_outcome.outcome_id == "outcome-0130"
    )
    sv_target = sv_holdout[sv_target_index]

    def _mutate_sv_row(
        row: Any,
        *,
        settlement_date: Any | None = None,
        snapshot_time: datetime | None = None,
        prediction_time: datetime | None = None,
    ) -> Any:
        mapping = dict(row.mapping)
        if snapshot_time is not None:
            mapping["feature_snapshot_time"] = snapshot_time
        if prediction_time is not None:
            mapping["prediction_origin_time"] = prediction_time
        deal_outcome = (
            replace(row.deal_outcome, settlement_date=settlement_date)
            if settlement_date is not None and row.deal_outcome is not None
            else row.deal_outcome
        )
        return replace(
            row,
            mapping=mapping,
            deal_outcome=deal_outcome,
            label_maturity_time=(
                row.temporal_value + timedelta(days=1)
                if settlement_date is not None
                else row.label_maturity_time
            ),
        )

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        unexpected_fit,
    )

    # Counterexamples A & B: canonical settlement_date == observation_date (2026-03-07)
    # with duration_days=30, tested both at 2026-03-08 (exact Codex2 case) and 2026-03-07.
    same_day_settlement = base_sv_rows[130]["observation_date"]
    for snap_dt, pred_dt in (
        (
            datetime(2026, 3, 8, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 3, 8, 0, 0, 0, 1, tzinfo=UTC),
        ),
        (None, None),
    ):
        same_day_raw = [dict(r) for r in base_sv_rows]
        same_day_raw[130]["settlement_date"] = same_day_settlement
        if snap_dt is not None:
            same_day_raw[130]["feature_snapshot_time"] = snap_dt
        if pred_dt is not None:
            same_day_raw[130]["prediction_origin_time"] = pred_dt
        same_day_loaded = replace(sv_loaded, rows=tuple(same_day_raw))
        same_day_prepared = prepare_model_rows(sv_spec, same_day_loaded)

        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            _temporal_split(same_day_prepared, holdout_fraction=sv_spec.holdout_fraction)

        same_day_holdout = tuple(
            _mutate_sv_row(
                row,
                settlement_date=same_day_settlement,
                snapshot_time=snap_dt,
                prediction_time=pred_dt,
            )
            if idx == sv_target_index
            else row
            for idx, row in enumerate(sv_holdout)
        )
        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            _validate_survival_temporally(sv_spec, sv_train, same_day_holdout)

        same_day_transport = FakeGcsTransport()
        same_day_repo = InMemoryLearningHubRepository()
        same_day_app = BoundedModelTrainingRelease(
            source=SimpleNamespace(
                inventory=lambda _s: None,
                load=lambda _s, _b, loaded_rows=same_day_loaded: loaded_rows,
            ),
            service=LearningHubService(repository=same_day_repo),
            artifact_store=GcsArtifactStore(
                "gs://oday-model-artifacts/production",
                same_day_transport,
            ),
            git_sha="abc1234",
            actor="ml-training-operator",
            decision_policy=default_model_performance_drift_policy("tenant-modeling"),
        )
        with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
            same_day_app.train(spec=sv_spec, version="2026.07.24.9", bounds=sv_loaded.bounds, data_origin="simulated")
        assert not same_day_transport.objects
        assert same_day_repo.get_model_version(sv_spec.model_name, "2026.07.24.9") is None
        assert same_day_repo.get_model_card(sv_spec.model_name, "2026.07.24.9") is None

    # Counterexample C: contradictory settlement_date < observation_date (2026-03-06 < 2026-03-07)
    earlier_settlement = datetime(2026, 3, 6, tzinfo=UTC).date()
    earlier_raw = [dict(r) for r in base_sv_rows]
    earlier_raw[130]["settlement_date"] = earlier_settlement
    earlier_loaded = replace(sv_loaded, rows=tuple(earlier_raw))

    with pytest.raises(ModelReadyDataError, match="cannot precede observation_date"):
        prepare_model_rows(sv_spec, earlier_loaded)

    pre_settlement_snap = datetime(2026, 3, 5, 0, 0, 0, tzinfo=UTC)
    pre_settlement_pred = datetime(2026, 3, 5, 0, 0, 0, 1, tzinfo=UTC)
    earlier_prepared = tuple(
        _mutate_sv_row(
            row,
            settlement_date=earlier_settlement,
            snapshot_time=pre_settlement_snap,
            prediction_time=pre_settlement_pred,
        )
        if row is sv_target
        else row
        for row in sv_prepared
    )
    with pytest.raises(ModelReadyDataError, match="cannot precede observation_date"):
        _temporal_split(earlier_prepared, holdout_fraction=sv_spec.holdout_fraction)

    earlier_holdout = tuple(
        _mutate_sv_row(
            row,
            settlement_date=earlier_settlement,
            snapshot_time=pre_settlement_snap,
            prediction_time=pre_settlement_pred,
        )
        if idx == sv_target_index
        else row
        for idx, row in enumerate(sv_holdout)
    )
    with pytest.raises(ModelReadyDataError, match="cannot precede observation_date"):
        _validate_survival_temporally(sv_spec, sv_train, earlier_holdout)

    earlier_transport = FakeGcsTransport()
    earlier_repo = InMemoryLearningHubRepository()
    earlier_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: earlier_loaded),
        service=LearningHubService(repository=earlier_repo),
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", earlier_transport),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy("tenant-modeling"),
    )
    with pytest.raises(ModelReadyDataError, match="cannot precede observation_date"):
        earlier_app.train(spec=sv_spec, version="2026.07.24.10", bounds=sv_loaded.bounds, data_origin="simulated")
    assert not earlier_transport.objects
    assert earlier_repo.get_model_version(sv_spec.model_name, "2026.07.24.10") is None
    assert earlier_repo.get_model_card(sv_spec.model_name, "2026.07.24.10") is None

    # Equal canonical settlement boundary (2026-04-06 00:00 UTC) must reject before fitting or writes.
    sv_settlement_at = datetime(2026, 4, 6, 0, 0, 0, tzinfo=UTC)
    sv_equal_raw = [dict(r) for r in base_sv_rows]
    sv_equal_raw[130]["feature_snapshot_time"] = sv_settlement_at - timedelta(microseconds=1)
    sv_equal_raw[130]["prediction_origin_time"] = sv_settlement_at
    sv_equal_loaded = replace(sv_loaded, rows=tuple(sv_equal_raw))
    sv_equal_prepared = prepare_model_rows(sv_spec, sv_equal_loaded)
    with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
        _temporal_split(sv_equal_prepared, holdout_fraction=sv_spec.holdout_fraction)

    sv_equal_holdout = tuple(
        _mutate_sv_row(
            row,
            snapshot_time=sv_settlement_at - timedelta(microseconds=1),
            prediction_time=sv_settlement_at,
        )
        if idx == sv_target_index
        else row
        for idx, row in enumerate(sv_holdout)
    )
    with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
        _validate_survival_temporally(sv_spec, sv_train, sv_equal_holdout)

    sv_equal_transport = FakeGcsTransport()
    sv_equal_repo = InMemoryLearningHubRepository()
    sv_equal_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: sv_equal_loaded),
        service=LearningHubService(repository=sv_equal_repo),
        artifact_store=GcsArtifactStore(
            "gs://oday-model-artifacts/production", sv_equal_transport
        ),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy("tenant-modeling"),
    )
    with pytest.raises(ModelReadyDataError, match="survival outcome is already known"):
        sv_equal_app.train(spec=sv_spec, version="2026.07.24.11", bounds=sv_loaded.bounds, data_origin="simulated")
    assert not sv_equal_transport.objects
    assert sv_equal_repo.get_model_version(sv_spec.model_name, "2026.07.24.11") is None
    assert sv_equal_repo.get_model_card(sv_spec.model_name, "2026.07.24.11") is None

    # Valid strict boundary: 1 microsecond before canonical settlement_date 2026-04-06 passes.
    class PassBoundarySurvivalAdapter:
        def __init__(self, *, model_version: str = "avm-liquidity-coxph-v1", **_kwargs: Any) -> None:
            self.model_version = model_version
            self.training_metadata = {"sample_count": 0, "event_count": 0}
            self._mean_duration = 0.0

        def fit(self, records: Any) -> Any:
            items = list(records)
            self._mean_duration = sum(r.duration_days for r in items) / len(items)
            self.training_metadata = {
                "sample_count": len(items),
                "event_count": sum(1 for r in items if r.sold),
            }
            return self

        def predict(self, _features: dict[str, float]) -> Any:
            return SimpleNamespace(expected_days=max(1.0, self._mean_duration - 2.0))

        def serialize_artifact(self) -> str:
            return json.dumps({"model_version": self.model_version})

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        PassBoundarySurvivalAdapter,
    )

    sv_valid_raw = [dict(r) for r in base_sv_rows]
    sv_valid_raw[130]["feature_snapshot_time"] = sv_settlement_at - timedelta(microseconds=2)
    sv_valid_raw[130]["prediction_origin_time"] = sv_settlement_at - timedelta(microseconds=1)
    sv_valid_loaded = replace(sv_loaded, rows=tuple(sv_valid_raw))
    sv_valid_prepared = prepare_model_rows(sv_spec, sv_valid_loaded)
    sv_valid_train, sv_valid_holdout = _temporal_split(
        sv_valid_prepared, holdout_fraction=sv_spec.holdout_fraction
    )
    assert len(sv_valid_train) == 75
    assert len(sv_valid_holdout) == 32
    sv_valid_report = _validate_survival_temporally(sv_spec, sv_valid_train, sv_valid_holdout)
    assert sv_valid_report.passed
    assert all(seg["comparison"]["wape_comparable"] is True for seg in sv_valid_report.segments)

    sv_valid_transport = FakeGcsTransport()
    sv_valid_repo = InMemoryLearningHubRepository()
    sv_valid_app = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: sv_valid_loaded),
        service=LearningHubService(repository=sv_valid_repo),
        artifact_store=GcsArtifactStore(
            "gs://oday-model-artifacts/production", sv_valid_transport
        ),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy("tenant-modeling"),
    )
    sv_valid_result = sv_valid_app.train(
        spec=sv_spec, version="2026.07.24.12", bounds=sv_loaded.bounds, data_origin="simulated"
    )
    assert sv_valid_result.temporal_validation.passed
    sv_card = sv_valid_repo.get_model_card(sv_spec.model_name, "2026.07.24.12")
    assert sv_card is not None
    assert sv_card.is_complete
    assert sv_card.to_dict()["segment_metrics"] == (
        sv_valid_result.temporal_validation.to_dict()["segments"]
    )


def test_survival_maturity_excludes_post_cutoff_settlements_and_isolates_future_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = MODEL_SPECS["avm-liquidity"]
    base_rows = _raw_liquidity_rows()
    loaded = LoadedModelReadyRows(
        rows=tuple(base_rows),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            1000,
        ),
        query_sha256="d" * 64,
        as_of_time=datetime(2027, 1, 1, tzinfo=UTC),
    )

    # 1. prepare_model_rows rejects survival rows settling after as_of_time or sold without settlement_date.
    immature_as_of_loaded = replace(
        loaded,
        as_of_time=datetime(2026, 3, 25, tzinfo=UTC),
    )
    with pytest.raises(ModelReadyDataError, match="not mature at training as_of_time"):
        prepare_model_rows(spec, immature_as_of_loaded)

    missing_settlement_rows = list(base_rows)
    sold_index = next(i for i, row in enumerate(missing_settlement_rows) if row["sold"])
    missing_settlement_rows[sold_index] = {
        **missing_settlement_rows[sold_index],
        "settlement_date": None,
    }
    with pytest.raises(ModelReadyDataError, match="settlement_date"):
        prepare_model_rows(spec, replace(loaded, rows=tuple(missing_settlement_rows)))

    # 2. Direct _validate_survival_temporally rejects an injected post-cutoff-settling row
    # even if its cached label_maturity_time was reset to observation_date.
    prepared = prepare_model_rows(spec, loaded)
    training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)
    cutoff = min(row.temporal_value for row in holdout)
    immature_row = next(
        row
        for row in prepared
        if row.deal_outcome is not None and row.deal_outcome.outcome_id == "outcome-0127"
    )
    spoofed_immature_row = replace(
        immature_row,
        label_maturity_time=immature_row.temporal_value,
        mapping={
            **dict(immature_row.mapping),
            "label_maturity_time": immature_row.temporal_value,
        },
    )
    with pytest.raises(ModelReadyDataError, match="not mature by holdout cutoff"):
        _validate_survival_temporally(spec, (*training, spoofed_immature_row), holdout)

    # 3. Short survival window where all pre-cutoff rows mature after cutoff fails closed.
    short_loaded = replace(loaded, rows=tuple(base_rows[:40]))
    short_prepared = prepare_model_rows(spec, short_loaded)
    with pytest.raises(ModelReadyDataError, match="immature row"):
        _temporal_split(short_prepared, holdout_fraction=spec.holdout_fraction)

    # 4. Mutating rows that settle/mature on or after cutoff leaves training & baseline unchanged.
    captured_records: list[list[tuple[str | None, float, bool]]] = []

    class CapturingSurvivalAdapter:
        def __init__(self, *, model_version: str = "avm-liquidity-coxph-v1", **_kwargs: Any) -> None:
            self.model_version = model_version
            self._mean_duration = 0.0

        def fit(self, records: Any) -> Any:
            items = list(records)
            captured_records.append(
                [(item.valuation_id, item.duration_days, item.sold) for item in items]
            )
            self._mean_duration = sum(r.duration_days for r in items) / len(items)
            return self

        def predict(self, _features: dict[str, float]) -> Any:
            return SimpleNamespace(expected_days=max(1.0, self._mean_duration - 2.0))

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter",
        CapturingSurvivalAdapter,
    )

    cutoff_date = cutoff.date()
    mutated_rows: list[dict[str, Any]] = []
    for row in base_rows:
        obs_date = row["observation_date"]
        dur_days = int(row["duration_days"])
        if obs_date >= cutoff_date or (obs_date + timedelta(days=dur_days)) >= cutoff_date:
            new_dur = float(dur_days + 50)
            if row["sold"]:
                mutated_rows.append(
                    {
                        **row,
                        "duration_days": new_dur,
                        "settlement_price": float(row["settlement_price"]) * 2.0,
                        "settlement_date": obs_date + timedelta(days=int(new_dur)),
                    }
                )
            elif obs_date < cutoff_date:
                mutated_rows.append(
                    {
                        **row,
                        "sold": True,
                        "duration_days": new_dur,
                        "settlement_price": 2_000_000.0,
                        "settlement_date": obs_date + timedelta(days=int(new_dur)),
                        "no_deal_reason_code": None,
                    }
                )
            else:
                mutated_rows.append(
                    {
                        **row,
                        "duration_days": new_dur,
                    }
                )
        else:
            mutated_rows.append(row)

    mutated_loaded = replace(loaded, rows=tuple(mutated_rows))
    mutated_prepared = prepare_model_rows(spec, mutated_loaded)
    m_training, m_holdout = _temporal_split(
        mutated_prepared,
        holdout_fraction=spec.holdout_fraction,
    )

    base_report = _validate_survival_temporally(spec, training, holdout)
    mutated_report = _validate_survival_temporally(spec, m_training, m_holdout)

    assert base_report.cutoff == mutated_report.cutoff
    assert base_report.training_rows == mutated_report.training_rows
    assert captured_records[0] == captured_records[1]
    assert base_report.evaluation_evidence["baseline"]["prediction_sum"] == pytest.approx(
        mutated_report.evaluation_evidence["baseline"]["prediction_sum"]
    )
    assert (
        mutated_report.evaluation_evidence["actual_sum"]
        > base_report.evaluation_evidence["actual_sum"]
    )


def test_regression_metrics_and_temporal_validation_preserve_tiny_positive_normalized_mae_semantics() -> None:
    import numpy as np

    tiny_labels = np.full(7, 1e-10, dtype=float)
    zero_preds = np.zeros(7, dtype=float)
    tiny_metrics, tiny_evidence = _regression_metrics(tiny_labels, zero_preds)
    assert tiny_metrics["mae"] == pytest.approx(1e-10)
    assert tiny_metrics["wape"] == pytest.approx(1.0)
    assert tiny_metrics["normalized_mae"] == pytest.approx(0.1)
    assert tiny_evidence["wape_available"] is True
    assert tiny_evidence["wape_unavailable_reason"] is None

    zero_labels = np.zeros(7, dtype=float)
    zero_metrics, zero_evidence = _regression_metrics(zero_labels, zero_preds)
    assert zero_metrics["mae"] == 0.0
    assert zero_metrics["wape"] is None
    assert zero_metrics["normalized_mae"] is None
    assert zero_evidence["wape_available"] is False
    assert zero_evidence["wape_unavailable_reason"] == "zero_actual_denominator"

    spec = MODEL_SPECS["forecastops"]
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(200)))
    training, holdout = _temporal_split(prepared, holdout_fraction=0.20)

    def _with_label(row: Any, value: float) -> Any:
        return replace(
            row,
            mapping={
                **dict(row.mapping),
                "labels": {**dict(row.mapping["labels"]), spec.label_name: value},
            },
        )

    class ConstantEstimator:
        def __init__(self, prediction: float) -> None:
            self._prediction = prediction

        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(self._prediction for _ in rows)

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            return tuple(-1e-9 for _ in rows), tuple(1e-9 for _ in rows)

    tiny_holdout = tuple(_with_label(row, 1e-10) for row in holdout)
    pass_report = _validate_regression_temporally(
        spec,
        training,
        tiny_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=ConstantEstimator(0.0),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert pass_report.passed
    assert pass_report.metrics["wape"] == pytest.approx(1.0)
    assert pass_report.metrics["normalized_mae"] == pytest.approx(0.1)
    assert pass_report.comparison["wape_comparable"] is True
    for seg in pass_report.segments:
        assert seg["metrics"]["wape"] == pytest.approx(1.0)
        assert seg["metrics"]["normalized_mae"] == pytest.approx(0.1)
        assert seg["comparison"]["wape_comparable"] is True

    fail_report = _validate_regression_temporally(
        spec,
        training,
        tiny_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=ConstantEstimator(5e-10),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert not fail_report.passed
    assert fail_report.metrics["wape"] == pytest.approx(4.0)
    assert fail_report.metrics["normalized_mae"] == pytest.approx(0.4)
    assert any("temporal normalized_mae 0.400000 exceeds 0.350000" in rule for rule in fail_report.failed_rules)

    # Segment-level boundary: store-1 normal positive actuals, store-2 tiny positive actuals (1e-10)
    mixed_tiny_holdout = tuple(
        _with_label(row, 1e-10) if row.segment_value == "store-2" else row
        for row in holdout
    )

    class SegmentBoundaryEstimator:
        def __init__(self, store2_pred: float) -> None:
            self._store2_pred = store2_pred

        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(
                self._store2_pred
                if row["store_id"] == "store-2"
                else float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])
                for row in rows
            )

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return tuple(v - 10.0 for v in point), tuple(v + 10.0 for v in point)

    seg_pass_report = _validate_regression_temporally(
        spec,
        training,
        mixed_tiny_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=SegmentBoundaryEstimator(0.0),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert seg_pass_report.passed
    by_seg_pass = {seg["segment_value"]: seg for seg in seg_pass_report.segments}
    assert by_seg_pass["store-2"]["metrics"]["wape"] == pytest.approx(1.0)
    assert by_seg_pass["store-2"]["metrics"]["normalized_mae"] == pytest.approx(0.1)
    assert by_seg_pass["store-2"]["comparison"]["wape_comparable"] is True

    seg_fail_report = _validate_regression_temporally(
        spec,
        training,
        mixed_tiny_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=SegmentBoundaryEstimator(5e-10),
            resolved_algorithm="lightgbm_quantile",
        ),
    )
    assert not seg_fail_report.passed
    by_seg_fail = {seg["segment_value"]: seg for seg in seg_fail_report.segments}
    assert by_seg_fail["store-2"]["metrics"]["wape"] == pytest.approx(4.0)
    assert by_seg_fail["store-2"]["metrics"]["normalized_mae"] == pytest.approx(0.4)
    assert any(
        "store_id=store-2 normalized_mae 0.400000 exceeds 0.350000" in rule
        for rule in seg_fail_report.failed_rules
    )


def test_non_forecast_sitescore_and_end_to_end_train_persist_traceable_evidence() -> None:
    # 1. Non-Forecast regression model (sitescore)
    sitescore_spec = MODEL_SPECS["sitescore"]
    start = datetime(2026, 1, 1, tzinfo=UTC)
    sitescore_rows = []
    for index in range(300):
        opened = start + timedelta(days=index // 2)
        fmt = "flagship" if index % 2 == 0 else "express"
        prior_rev = 500_000.0 + index * 1000.0
        sitescore_rows.append(
            {
                "view_name": "candidate_site_view",
                "view_version": "candidate-site-view-v2",
                "entity_id": f"site-{index:04d}",
                "tenant_id": "tenant-1",
                "store_id": f"site-{index:04d}",
                "h3_index": "894ba06299fffff",
                "target_format_code": fmt,
                "opened_on": opened.date(),
                "feature_snapshot_time": opened - timedelta(days=1),
                "prediction_origin_time": opened,
                "label_maturity_time": opened + timedelta(days=90),
                "source_snapshot_ids": [f"site-snap-{index:04d}"],
                "data_quality_score": 1.0,
                "confidence": 0.95,
                "is_training_eligible": True,
                "latitude": 25.033,
                "longitude": 121.565,
                "geocode_confidence": 0.95,
                "prior_90d_cell_net_revenue": prior_rev,
                "prior_90d_cell_transaction_count": 1000 + index,
                "prior_90d_cell_store_count": 3,
                "realized_90d_net_revenue": prior_rev * 1.05,
            }
        )
    sitescore_loaded = LoadedModelReadyRows(
        rows=tuple(sitescore_rows),
        relation=sitescore_spec.relation,
        bounds=DataBounds(start, datetime(2026, 7, 1, tzinfo=UTC), 1000),
        query_sha256="c" * 64,
        as_of_time=datetime(2026, 10, 1, tzinfo=UTC),
    )
    ss_prepared = prepare_model_rows(sitescore_spec, sitescore_loaded)
    ss_train, ss_holdout = _temporal_split(ss_prepared, holdout_fraction=sitescore_spec.holdout_fraction)

    class SiteEstimator:
        def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
            return tuple(float(r["prior_90d_cell_net_revenue"]) * 1.05 for r in rows)

        def predict_interval(
            self,
            rows: list[dict[str, Any]],
        ) -> tuple[tuple[float, ...], tuple[float, ...]]:
            point = self.predict(rows)
            return tuple(v * 0.9 for v in point), tuple(v * 1.1 for v in point)

    ss_report = _validate_regression_temporally(
        sitescore_spec,
        ss_train,
        ss_holdout,
        trainer=lambda **_kwargs: SimpleNamespace(
            estimator=SiteEstimator(),
            resolved_algorithm="catboost_regressor",
        ),
    )
    assert ss_report.passed
    assert {seg["segment_value"] for seg in ss_report.segments} == {"express", "flagship"}
    assert all(seg["comparison"]["wape_comparable"] is True for seg in ss_report.segments)

    # 2. End-to-end Forecast BoundedModelTrainingRelease.train() artifact + ModelCard wiring
    pytest.importorskip("lightgbm")
    forecast_spec = MODEL_SPECS["forecastops"]
    loaded_forecast = _loaded(_raw_forecast_rows(200))
    policy = DecisionPolicy(
        policy_version_id="test-forecast-policy-v1:tenant-1",
        policy_label="test-forecast-policy-v1",
        policy_id="test-forecast-policy",
        policy_version="1.0.0",
        policy_kind=MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
        tenant_id="tenant-1",
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        parameters={
            "metric_thresholds_by_model": {
                forecast_spec.model_name: {
                    "normalized_mae": {"max_value": 2.0, "higher_is_better": False},
                    "p80_coverage": {"min_value": 0.0, "higher_is_better": True},
                }
            }
        },
        declared_inputs=("metrics", "baseline_metrics"),
        change_reason="Integration test bounded validation",
        approved_by="test-owner",
        owner_role="model-risk-owner",
    )
    transport = FakeGcsTransport()
    repository = InMemoryLearningHubRepository()
    service = LearningHubService(repository=repository)
    application = BoundedModelTrainingRelease(
        source=SimpleNamespace(inventory=lambda _s: None, load=lambda _s, _b: loaded_forecast),
        service=service,
        artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", transport),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=policy,
    )
    result = application.train(
        spec=replace(forecast_spec, max_normalized_mae=2.0, min_p80_coverage=0.0),
        version="2026.07.24.2",
        bounds=loaded_forecast.bounds,
        data_origin="simulated",
    )
    temporal_payload = next(
        json.loads(raw.decode("utf-8"))
        for (_bucket, key), (raw, _obj) in transport.objects.items()
        if "temporal_validation" in key
    )
    assert temporal_payload["baseline_name"] == "temporal_training_mean"
    assert temporal_payload["comparison"]["wape_comparable"] is True
    assert len(temporal_payload["segments"]) == 2
    assert all("baseline_metrics" in seg and "comparison" in seg for seg in temporal_payload["segments"])

    stored_version = repository.get_model_version(forecast_spec.model_name, "2026.07.24.2")
    assert stored_version is not None
    assert all(isinstance(val, float) for val in stored_version.metrics.values())
    assert "temporal_wape" in stored_version.metrics
    assert "temporal_bias" in stored_version.metrics
    stored_card = repository.get_model_card(forecast_spec.model_name, "2026.07.24.2")
    assert stored_card is not None
    assert stored_card.is_complete
    assert stored_card.to_dict()["segment_metrics"] == (
        result.temporal_validation.to_dict()["segments"]
    )


class _HorizonEstimator:
    """Exact horizon average scaled by ``factor`` plus ``offset`` per horizon week."""

    def __init__(
        self,
        *,
        factor: float = 1.0,
        offset: float = 0.0,
        interval: float | None = 50.0,
    ) -> None:
        self.factor = factor
        self.offset = offset
        self.interval = interval

    def predict(self, rows: list[dict[str, Any]]) -> tuple[float, ...]:
        return tuple(
            (float(row["revenue_lag_1"]) + 35.0 * float(row["horizon_weeks"])) * self.factor
            + self.offset * float(row["horizon_weeks"])
            for row in rows
        )

    def predict_interval(
        self, rows: list[dict[str, Any]]
    ) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
        if self.interval is None:
            return None
        point = self.predict(rows)
        return (
            tuple(value - self.interval for value in point),
            tuple(value + self.interval for value in point),
        )


def _estimator_trainer(**options: Any) -> Any:
    return lambda **_kwargs: SimpleNamespace(
        estimator=_HorizonEstimator(**options),
        resolved_algorithm="lightgbm_regressor",
    )


def test_horizon_and_cohort_evidence_compares_the_same_rolling_origins() -> None:
    spec = replace(MODEL_SPECS["forecastops"], holdout_fraction=0.5)
    prepared = prepare_model_rows(spec, _loaded(_raw_forecast_rows(400)))
    training, full_holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)

    def horizon(row: Any) -> int:
        return row.mapping["features"]["horizon_weeks"]

    # store-2 keeps three w12 origins and loses every w8 origin.
    kept_w12 = 0
    holdout = []
    for row in full_holdout:
        if row.segment_value == "store-2" and horizon(row) == 8:
            continue
        if row.segment_value == "store-2" and horizon(row) == 12:
            kept_w12 += 1
            if kept_w12 > 3:
                continue
        holdout.append(row)

    report = _validate_regression_temporally(
        spec, training, tuple(holdout), trainer=_estimator_trainer(offset=10.0)
    )
    by_horizon = {entry["horizon_weeks"]: entry for entry in report.horizons}
    assert list(by_horizon) == [4, 8, 12, 24]
    assert all(entry["release_gating"] is False for entry in by_horizon.values())

    training_mean = sum(row.mapping["labels"][spec.label_name] for row in training) / len(training)
    for weeks, coverage in ((4, 1.0), (8, 0.0), (12, 0.0)):
        rows = [row for row in holdout if horizon(row) == weeks]
        actuals = [row.mapping["labels"][spec.label_name] for row in rows]
        entry = by_horizon[weeks]
        assert entry["comparable"] is True
        assert entry["reason"] is None
        assert entry["record_count"] == entry["evidence"]["record_count"] == len(rows)
        assert entry["training_record_count"] == sum(horizon(row) == weeks for row in training)
        origins = {row.mapping["prediction_origin_time"] for row in rows}
        assert entry["rolling_origin_count"] == len(origins)
        assert entry["first_rolling_origin"] == min(origins).isoformat()
        assert entry["last_rolling_origin"] == max(origins).isoformat()
        assert entry["metrics"]["mae"] == pytest.approx(10.0 * weeks)
        assert entry["metrics"]["bias"] == pytest.approx(10.0 * weeks)
        assert entry["metrics"]["wape"] == pytest.approx(10.0 * weeks * len(rows) / sum(actuals))
        assert entry["metrics"]["p80_coverage"] == coverage
        baseline_error = sum(abs(training_mean - actual) for actual in actuals)
        assert entry["baseline_metrics"]["mae"] == pytest.approx(baseline_error / len(rows))
        assert entry["baseline_metrics"]["wape"] == pytest.approx(baseline_error / sum(actuals))
        assert entry["baseline_metrics"]["p80_coverage"] is None
        assert entry["comparison"]["mae_delta"] == pytest.approx(
            10.0 * weeks - baseline_error / len(rows)
        )
        assert entry["comparison"]["interval_coverage_non_comparable_reason"] == (
            "baseline_prediction_interval_unavailable"
        )

    # The snapshot holds w24 rows, but none of their origins reach the holdout.
    assert any(horizon(row) == 24 for row in prepared)
    assert by_horizon[24]["comparable"] is False
    assert by_horizon[24]["reason"] == "no_holdout_observations"
    assert by_horizon[24]["rolling_origin_count"] == 0
    assert "metrics" not in by_horizon[24]

    def cohort(weeks: int, store: str) -> Any:
        return next(
            entry for entry in by_horizon[weeks]["cohorts"] if entry["segment_value"] == store
        )

    assert cohort(8, "store-1")["comparable"] is True
    assert cohort(8, "store-2")["reason"] == "no_holdout_observations"
    assert cohort(12, "store-2")["reason"] == "insufficient_holdout_rows"
    assert cohort(12, "store-2")["record_count"] == 3
    assert "metrics" not in cohort(12, "store-2")

    # A zero-actual cohort keeps its MAE but is never reported as a perfect ratio.
    zeroed = tuple(
        replace(
            row,
            mapping={**row.mapping, "labels": {spec.label_name: 0.0}},
        )
        if horizon(row) == 8
        else row
        for row in holdout
    )
    zero_report = _validate_regression_temporally(
        spec, training, zeroed, trainer=_estimator_trainer(offset=10.0, interval=None)
    )
    zero_w8 = next(entry for entry in zero_report.horizons if entry["horizon_weeks"] == 8)
    assert zero_w8["comparable"] is False
    assert zero_w8["reason"] == "zero_actual_denominator"
    assert zero_w8["metrics"]["wape"] is None
    assert zero_w8["metrics"]["mae"] > 0.0
    assert zero_w8["metrics"]["p80_coverage"] is None
    assert zero_w8["evidence"]["candidate"]["interval_unavailable_reason"] == (
        "prediction_interval_unavailable"
    )
    json.dumps(zero_report.to_dict(), allow_nan=False)


def _release_backend(
    tmp_path: Path, durable: bool
) -> tuple[SqliteEngine | None, LearningHubService]:
    if not durable:
        return None, LearningHubService(repository=InMemoryLearningHubRepository())
    engine = SqliteEngine(str(tmp_path / "release.db"))
    return engine, LearningHubService(
        repository=DurableLearningHubRepository(SqliteDocumentStore(engine)),
        audit_log=DurableAuditLog(engine),
    )


def _request_isolated_release(
    service: LearningHubService,
    *,
    version: str,
    release_type: ReleaseType,
    rollback_target: str,
    approval_id: str,
) -> Any:
    return service.request_release(
        model_name=DEFAULT_MODEL_NAME,
        version=version,
        release_type=release_type,
        reason="isolated release test",
        approval_id=approval_id,
        rollback_target=rollback_target,
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("forecastops",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        expected_release_revision=service.repository.get_release_revision(DEFAULT_MODEL_NAME),
        idempotency_key=approval_id,
    )


def _assert_release_blocked(service: LearningHubService, version: str, *reasons: str) -> None:
    for release_type in (ReleaseType.CANARY, ReleaseType.FULL):
        with pytest.raises(LearningHubError, match="backtest gate failed") as blocked:
            _request_isolated_release(
                service,
                version=version,
                release_type=release_type,
                rollback_target="1.0.0",
                approval_id=f"approval-blocked-{release_type.value}",
            )
        assert all(reason in str(blocked.value) for reason in reasons)
    assert (
        service.repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.PRODUCTION).version == "1.0.0"
    )
    assert service.repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.CANARY) is None


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_forecast_train_receipt_traces_dataset_baseline_candidate_and_horizons(
    tmp_path: Path, durable: bool
) -> None:
    pytest.importorskip("lightgbm")
    spec = replace(MODEL_SPECS["forecastops"], max_normalized_mae=2.0, min_p80_coverage=0.0)
    base_policy = default_model_performance_drift_policy()
    policy = replace(
        base_policy,
        parameters={
            "metric_thresholds_by_model": {
                spec.model_name: {
                    "normalized_mae": {"max_value": 2.0, "higher_is_better": False},
                    "p80_coverage": {"min_value": 0.0, "higher_is_better": True},
                }
            }
        },
    )
    # Explicit measured scores flow end-to-end into the snapshot and receipt.
    rows = _raw_forecast_rows(200)
    for row in rows[:50]:
        row["data_quality_score"] = 0.9
        row["confidence"] = 0.85
    for row in rows[50:]:
        row["data_quality_score"] = 1.0
        row["confidence"] = 0.95
    loaded = _loaded(rows)
    transport = FakeGcsTransport()
    engine, service = _release_backend(tmp_path, durable)
    try:
        application = BoundedModelTrainingRelease(
            source=SimpleNamespace(load=lambda _s, _b: loaded),
            service=service,
            artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", transport),
            git_sha="abc1234",
            actor="ml-training-operator",
            decision_policy=policy,
        )
        result = application.train(spec=spec, version="2026.07.24.2", bounds=loaded.bounds, data_origin="simulated")

        receipt = service.repository.get_backtest_receipt(spec.model_name, "2026.07.24.2")
        assert receipt.passed
        assert receipt.receipt_id == result.backtest_receipt_id
        assert result.to_dict()["backtest_receipt_id"] == receipt.receipt_id
        assert receipt.dataset_snapshot_id == result.dataset_snapshot_id
        assert receipt.code_version == "abc1234"
        assert receipt.decision_policy_version_id == policy.policy_version_id

        evidence = receipt.calibration_summary
        pipeline = service.repository.get_backtest_receipt_by_id(evidence["pipeline_receipt_id"])
        assert pipeline.receipt_id != receipt.receipt_id
        assert dict(receipt.metrics) == dict(pipeline.metrics)
        assert dict(receipt.baseline_metrics) == dict(pipeline.baseline_metrics)
        assert evidence["metrics_basis"] == "grouped_out_of_fold_backtest"
        assert evidence["model_artifact_sha256"] == result.model_artifact_sha256
        assert evidence["sample_quality"] == {
            "source_field": "data_quality_score",
            "row_count": 200,
            "measured_row_count": 200,
            "unmeasured_row_count": 0,
            "minimum_measured_score": 0.9,
            "unavailable_reason": None,
            "confidence_measured_row_count": 200,
            "confidence_unmeasured_row_count": 0,
            "minimum_measured_confidence": 0.85,
            "confidence_unavailable_reason": None,
        }

        temporal = evidence["temporal_validation"]
        report = result.temporal_validation
        assert temporal["evaluated_estimator"] == "pre_cutoff_refit"
        assert temporal["baseline_name"] == "temporal_training_mean"
        assert temporal["metrics"] == dict(report.metrics)
        assert temporal["baseline_metrics"] == dict(report.baseline_metrics)
        assert {entry["segment_value"] for entry in temporal["segments"]} == {"store-1", "store-2"}
        assert [entry["reason"] for entry in temporal["horizons"]] == [
            None,
            "no_holdout_observations",
            "no_holdout_observations",
            "no_holdout_observations",
        ]
        assert set(receipt.horizon_metrics) == {"4"}
        assert receipt.horizon_metrics["4"]["baseline_mae"] == pytest.approx(
            report.horizons[0]["baseline_metrics"]["mae"]
        )
        assert receipt.horizon_metrics["4"]["baseline_p80_coverage"] == pytest.approx(
            report.horizons[0]["baseline_metrics"]["p80_coverage"]
        )

        bucket, key = receipt.report_artifact_uri.removeprefix("gs://").split("/", 1)
        stored_report = transport.download(bucket=bucket, key=key)
        assert compute_content_digest(stored_report) == receipt.report_sha256
        assert json.loads(stored_report) == json.loads(json.dumps(report.to_dict()))

        # Training registers a DEV candidate only; promotion stays a human step.
        stored = service.repository.get_model_version(spec.model_name, "2026.07.24.2")
        assert stored.stage is ModelStage.DEV
        assert all(
            service.repository.get_alias(spec.model_name, alias) is None for alias in ModelAlias
        )
    finally:
        if engine is not None:
            engine.close()


def _leaky_forecast_rows() -> list[dict[str, Any]]:
    """One holdout origin whose whole w4 label window is already mature."""
    rows = _raw_forecast_rows(200)
    mature_at = rows[145 + 2 * 27]["label_maturity_time"]
    rows[145]["feature_snapshot_time"] = mature_at - timedelta(microseconds=1)
    rows[145]["prediction_origin_time"] = mature_at
    return rows


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize(
    ("rows", "estimator", "reason", "scored"),
    [
        pytest.param(
            _raw_forecast_rows(200),
            {"factor": 2.0},
            "temporal normalized_mae 1.000000 exceeds 0.350000",
            True,
            id="absolute-threshold",
        ),
        pytest.param(
            # 0.34 is inside the absolute 0.35 gate but 0.0603 worse than the
            # baseline on the same holdout; the approved policy allows 0.05.
            _raw_forecast_rows(200),
            {"factor": 1.34, "interval": 5_000.0},
            "temporal holdout vs temporal_training_mean: normalized_mae degradation 0.0603 "
            "exceeds maximum allowed 0.05",
            True,
            id="worse-than-baseline",
        ),
        pytest.param(
            _raw_forecast_rows(200),
            {"interval": None},
            "temporal p80_coverage is unavailable (prediction_interval_unavailable)",
            True,
            id="missing-interval",
        ),
        pytest.param(
            # Every absolute gate passes; only the baseline interval is missing.
            _raw_forecast_rows(200),
            {},
            "temporal holdout vs temporal_training_mean: backtest metric p80_coverage "
            "missing required baseline metric for degradation comparison",
            True,
            id="missing-baseline-interval",
        ),
        pytest.param(
            [{**row, "daily_net_revenue": 0.0} for row in _raw_forecast_rows(200)],
            {},
            "temporal normalized_mae is unavailable due to zero actual denominator",
            True,
            id="zero-denominator",
        ),
        pytest.param(
            _leaky_forecast_rows(),
            {},
            "horizon label is already mature",
            False,
            id="leakage",
        ),
        pytest.param(
            _raw_forecast_rows(80),
            {},
            "clean rows are below minimum 90",
            False,
            id="insufficient-samples",
        ),
        pytest.param(
            # One store expands to 135 rows, above the 90-row minimum, and then
            # fails inside the real grouped trainer.
            _raw_forecast_rows(200)[::2],
            None,
            "OSSEstimatorError: grouped backtest requires at least two distinct groups",
            False,
            id="single-backtest-group",
        ),
    ],
)
def test_rejected_forecast_version_leaves_reason_and_cannot_be_promoted(
    tmp_path: Path,
    durable: bool,
    rows: list[dict[str, Any]],
    estimator: dict[str, Any] | None,
    reason: str,
    scored: bool,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    policy = default_model_performance_drift_policy()
    loaded = _loaded(rows)
    transport = FakeGcsTransport()
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        good = prepare_candidate(service, "1.0.0", decision_policy=policy)
        bad = prepare_candidate(service, "1.1.0", decision_policy=policy)
        _request_isolated_release(
            service,
            version=good.version,
            release_type=ReleaseType.FULL,
            rollback_target=good.version,
            approval_id="approval-full-good",
        )
        previous = repository.get_backtest_receipt(spec.model_name, bad.version)
        assert previous.passed

        application = BoundedModelTrainingRelease(
            source=SimpleNamespace(load=lambda _s, _b: loaded),
            service=service,
            artifact_store=GcsArtifactStore("gs://oday-model-artifacts/production", transport),
            git_sha="abc1234",
            actor="ml-training-operator",
            regression_trainer=(
                train_oss_estimator if estimator is None else _estimator_trainer(**estimator)
            ),
            decision_policy=policy,
        )
        with pytest.raises(ModelReadyDataError) as rejected:
            application.train(spec=spec, version=bad.version, bounds=loaded.bounds, data_origin="simulated")
        assert reason in str(rejected.value)

        receipt = repository.get_backtest_receipt(spec.model_name, bad.version)
        assert receipt.receipt_id != previous.receipt_id
        assert receipt.status is ValidationStatus.FAILED
        assert any(reason in failure.message for failure in receipt.failed_rules)
        assert repository.get_dataset_snapshot(receipt.dataset_snapshot_id) is not None
        assert receipt.dataset_snapshot_id != bad.dataset_snapshot_id
        assert receipt.decision_policy_version_id == policy.policy_version_id
        assert receipt.calibration_summary["sample_quality"]["measured_row_count"] == len(rows)
        assert receipt.calibration_summary["sample_quality"]["minimum_measured_score"] == 1.0
        if scored:
            assert receipt.calibration_summary["metrics_basis"] == "temporal_holdout"
            assert receipt.metrics["mae"] >= 0.0
            assert receipt.baseline_metrics["mae"] >= 0.0
            assert "p80_coverage" not in receipt.baseline_metrics
            assert receipt.report_sha256
        else:
            # Nothing was scored, so no metric may be implied.
            assert receipt.calibration_summary["metrics_basis"] == "not_evaluated"
            assert dict(receipt.metrics) == dict(receipt.horizon_metrics) == {}
            assert not transport.objects
        event = service.audit_log.list_events(correlation_id=receipt.receipt_id)[0]
        assert event.outcome == "failed"
        assert event.metadata["failed_rules"] == receipt.to_dict()["failed_rules"]

        _assert_release_blocked(service, bad.version, reason)
        assert repository.get_backtest_receipt(spec.model_name, good.version).passed
    finally:
        if engine is not None:
            engine.close()


def _stationary_forecast_rows(days: int = 100) -> list[dict[str, Any]]:
    """Four stores with a stable level and a five-day cycle the approved policy accepts."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    template = _raw_forecast_rows(1)[0]

    def revenue(store: int, day: int) -> float:
        return 1000.0 + 10.0 * store + 40.0 * ((day * 7 + store * 3) % 5 - 2)

    rows = []
    for day in range(days):
        observed = start + timedelta(days=day)
        for store in range(4):
            history = [revenue(store, day - lag) for lag in range(1, 29)]
            rows.append(
                {
                    **template,
                    "entity_id": f"store-{store}",
                    "store_id": f"store-{store}",
                    "feature_snapshot_time": observed,
                    "prediction_origin_time": observed + timedelta(microseconds=1),
                    "label_maturity_time": observed + timedelta(days=1),
                    "source_snapshot_ids": [f"snapshot-{store}-{day:04d}"],
                    "date": observed.date(),
                    "daily_net_revenue": revenue(store, day),
                    "revenue_lag_1": history[0],
                    "revenue_lag_7": history[6],
                    "rolling_mean_7": sum(history[:7]) / 7,
                    "rolling_mean_28": sum(history) / 28,
                }
            )
    return rows


def _policy_application(
    service: LearningHubService, loaded: LoadedModelReadyRows, **options: Any
) -> BoundedModelTrainingRelease:
    return BoundedModelTrainingRelease(
        source=SimpleNamespace(load=lambda _s, _b: loaded),
        service=service,
        artifact_store=GcsArtifactStore(
            "gs://oday-model-artifacts/production", FakeGcsTransport()
        ),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy=default_model_performance_drift_policy(),
        **options,
    )


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_approved_policy_needs_the_baseline_interval_and_keeps_both_snapshots(
    tmp_path: Path, durable: bool
) -> None:
    """Unmodified spec, approved policy and the real trainer on one data set."""
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    policy = default_model_performance_drift_policy()
    loaded = _loaded(_stationary_forecast_rows())
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        accepted = _policy_application(service, loaded).train(
            spec=spec, version="3.0.0", bounds=loaded.bounds, data_origin="simulated"
        )
        passed = repository.get_backtest_receipt(spec.model_name, "3.0.0")
        assert passed.passed
        p80_gate = next(gate for gate in passed.thresholds if gate.metric_name == "p80_coverage")
        assert p80_gate.max_degradation == 0.05
        assert passed.decision_policy_version_id == policy.policy_version_id
        temporal = passed.calibration_summary["temporal_validation"]
        assert temporal["failed_rules"] == []
        assert temporal["baseline_metrics"]["p80_coverage"] is not None
        assert temporal["comparison"]["interval_coverage_comparable"] is True
        assert temporal["comparison"]["p80_coverage_delta"] >= -0.05
        assert all(
            segment["comparison"]["interval_coverage_comparable"] is True
            for segment in temporal["segments"]
        )

        # Same rows, same fitted estimator; only the trainer's backtest is gone.
        def without_backtest(**kwargs: Any) -> Any:
            trained = train_oss_estimator(**kwargs)
            return SimpleNamespace(
                estimator=trained.estimator, resolved_algorithm=trained.resolved_algorithm
            )

        with pytest.raises(ModelReadyDataError, match="missing required baseline metric"):
            _policy_application(service, loaded, regression_trainer=without_backtest).train(
                spec=spec, version="3.0.1", bounds=loaded.bounds, data_origin="simulated"
            )
        missing = repository.get_backtest_receipt(spec.model_name, "3.0.1")
        assert missing.status is ValidationStatus.FAILED
        assert [failure.message for failure in missing.failed_rules] == [
            "temporal holdout vs temporal_training_mean: backtest metric p80_coverage missing "
            "required baseline metric for degradation comparison"
        ]
        # Identical content is the same data set, so both versions share its id.
        assert missing.dataset_snapshot_id == accepted.dataset_snapshot_id

        # A broken reload of the same sources and timestamps is another data set.
        zeroed = _loaded(
            [{**row, "daily_net_revenue": 0.0} for row in _stationary_forecast_rows()]
        )
        with pytest.raises(ModelReadyDataError, match="zero actual denominator"):
            _policy_application(service, zeroed).train(
                spec=spec, version="3.0.2", bounds=zeroed.bounds, data_origin="simulated"
            )
        rejected = repository.get_backtest_receipt(spec.model_name, "3.0.2")
        assert rejected.dataset_snapshot_id != accepted.dataset_snapshot_id

        for snapshot_id, rows in (
            (accepted.dataset_snapshot_id, loaded),
            (rejected.dataset_snapshot_id, zeroed),
        ):
            stored = repository.get_dataset_snapshot(snapshot_id)
            expected = prepare_model_rows(spec, rows)
            assert [(r.entity_id, dict(r.labels), dict(r.features)) for r in stored.records] == [
                (r.mapping["entity_id"], r.mapping["labels"], r.mapping["features"])
                for r in expected
            ]
        original, broken = (
            repository.get_dataset_snapshot(receipt.dataset_snapshot_id)
            for receipt in (passed, rejected)
        )
        assert original.source_snapshot_ids == broken.source_snapshot_ids
        assert original.time_range == broken.time_range

        assert repository.get_backtest_receipt(spec.model_name, "3.0.0").passed
        assert all(
            repository.get_alias(spec.model_name, alias) is None for alias in ModelAlias
        )
    finally:
        if engine is not None:
            engine.close()


def test_same_store_id_in_two_tenants_is_never_pooled_into_one_cohort() -> None:
    spec = MODEL_SPECS["forecastops"]
    rows = _raw_forecast_rows(200)
    for row in rows:
        if row["store_id"] == "store-2":
            row["tenant_id"], row["store_id"] = "tenant-2", "store-1"
    loaded = _loaded(rows)
    prepared = prepare_model_rows(spec, loaded)
    training, holdout = _temporal_split(prepared, holdout_fraction=spec.holdout_fraction)

    def tenant_w4(tenant: str) -> list[Any]:
        return [
            row
            for row in holdout
            if row.mapping["features"]["tenant_id"] == tenant
            and row.mapping["features"]["horizon_weeks"] == 4
        ]

    # Four w4 rows per tenant: eight together would clear the seven-row minimum.
    assert spec.minimum_segment_rows == 7
    report = _validate_regression_temporally(
        spec,
        training,
        (*tenant_w4("tenant-1")[:4], *tenant_w4("tenant-2")[:4]),
        trainer=_estimator_trainer(),
    )
    assert not report.passed
    assert report.segments == ()
    assert "no store_id segment has at least 7 temporal holdout rows" in report.failed_rules
    assert [
        (entry["tenant_id"], entry["segment_value"], entry["record_count"], entry["reason"])
        for entry in report.excluded_segments
    ] == [
        ("tenant-1", "store-1", 4, "insufficient_segment_rows"),
        ("tenant-2", "store-1", 4, "insufficient_segment_rows"),
    ]
    assert [
        (
            entry["tenant_id"],
            entry["record_count"],
            entry["training_record_count"],
            entry["reason"],
        )
        for entry in report.horizons[0]["cohorts"]
    ] == [
        (
            tenant,
            4,
            sum(
                row.mapping["features"]["tenant_id"] == tenant
                and row.mapping["features"]["horizon_weeks"] == 4
                for row in training
            ),
            "insufficient_holdout_rows",
        )
        for tenant in ("tenant-1", "tenant-2")
    ]

    # With enough rows each tenant is scored on its own, and a failure names it.
    def zero_tenant_2(row: Any) -> Any:
        if row.mapping["features"]["tenant_id"] != "tenant-2":
            return row
        return replace(row, mapping={**row.mapping, "labels": {spec.label_name: 0.0}})

    scored = _validate_regression_temporally(
        spec, training, tuple(map(zero_tenant_2, holdout)), trainer=_estimator_trainer()
    )
    assert [entry["tenant_id"] for entry in scored.segments] == ["tenant-1", "tenant-2"]
    assert [rule for rule in scored.failed_rules if "store_id=store-1" in rule] == [
        "tenant_id=tenant-2 store_id=store-1 normalized_mae is unavailable "
        "due to zero actual denominator"
    ]

    # The receipt names the tenant of every cohort it could not compare.
    minimum = len(tenant_w4("tenant-1")) + 1
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    with pytest.raises(ModelReadyDataError, match="no store_id segment has at least"):
        _policy_application(
            service, loaded, regression_trainer=_estimator_trainer()
        ).train(
            spec=replace(spec, minimum_segment_rows=minimum),
            version="3.0.0",
            bounds=loaded.bounds,
            data_origin="simulated",
        )
    evidence = service.repository.get_backtest_receipt(
        spec.model_name, "3.0.0"
    ).calibration_summary["temporal_validation"]
    for cohorts in (
        evidence["excluded_segments"],
        evidence["horizons"][0]["non_comparable_cohorts"],
    ):
        assert [(entry["tenant_id"], entry["segment_value"]) for entry in cohorts] == [
            ("tenant-1", "store-1"),
            ("tenant-2", "store-1"),
        ]


def test_full_dataset_training_failure_replaces_the_passing_receipt() -> None:
    """The temporal fit succeeds; the pipeline's fit on every row does not."""
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    prepare_candidate(
        service, "1.1.0", decision_policy=default_model_performance_drift_policy()
    )
    assert service.repository.get_backtest_receipt(spec.model_name, "1.1.0").passed
    loaded = _loaded(
        [row for row in _stationary_forecast_rows() if row["store_id"] == "store-0"]
    )

    def ungrouped_trainer(**kwargs: Any) -> Any:
        return train_oss_estimator(**{**kwargs, "backtest_groups": None})

    with pytest.raises(ModelReadyDataError, match="full-dataset training failed"):
        _policy_application(service, loaded, regression_trainer=ungrouped_trainer).train(
            spec=spec, version="1.1.0", bounds=loaded.bounds, data_origin="simulated"
        )
    receipt = service.repository.get_backtest_receipt(spec.model_name, "1.1.0")
    assert receipt.status is ValidationStatus.FAILED
    assert [failure.rule_name for failure in receipt.failed_rules] == [
        "backtest:full_dataset_training"
    ]
    assert "at least two distinct groups" in receipt.failed_rules[0].message
    assert receipt.calibration_summary["temporal_validation"]["passed"] is True


def _constant_store_rows() -> list[dict[str, Any]]:
    """Two constant stores: the time split is exact, the unseen store is not."""
    rows = _raw_forecast_rows(200)
    for row in rows:
        level = 1000.0 if row["store_id"] == "store-1" else 3000.0
        for name in (
            "daily_net_revenue",
            "revenue_lag_1",
            "revenue_lag_7",
            "rolling_mean_7",
            "rolling_mean_28",
        ):
            row[name] = level
    return rows


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_released_and_rollback_versions_cannot_be_retrained(
    tmp_path: Path, durable: bool
) -> None:
    """A released version keeps its data set, receipt and rollback evidence."""
    spec = MODEL_SPECS["forecastops"]
    policy = default_model_performance_drift_policy()
    loaded = _loaded(_raw_forecast_rows(200)[::2])
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
            prepare_candidate(service, version, decision_policy=policy)
        for version, release_type in (
            ("1.0.0", ReleaseType.FULL),
            ("1.1.0", ReleaseType.FULL),
            ("1.2.0", ReleaseType.CANARY),
            ("1.3.0", ReleaseType.SHADOW),
        ):
            _request_isolated_release(
                service,
                version=version,
                release_type=release_type,
                rollback_target="1.0.0",
                approval_id=f"approval-{version}",
            )

        def evidence(version: str) -> tuple[Any, ...]:
            return (
                repository.get_model_version(spec.model_name, version),
                repository.get_model_card(spec.model_name, version),
                repository.get_backtest_receipt(spec.model_name, version),
            )

        def refuse_retraining(version: str) -> None:
            before = evidence(version)
            application = _policy_application(service, loaded)
            application.source = SimpleNamespace(
                load=lambda *_args: pytest.fail("a released version must not be loaded")
            )
            with pytest.raises(ModelTrainingConfigurationError, match="already released"):
                application.train(spec=spec, version=version, bounds=loaded.bounds, data_origin="simulated")
            assert evidence(version) == before

        for version in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
            refuse_retraining(version)

        approved = repository.get_backtest_receipt(spec.model_name, "1.0.0")
        decision = _request_isolated_release(
            service,
            version="1.1.0",
            release_type=ReleaseType.ROLLBACK,
            rollback_target="1.0.0",
            approval_id="approval-rollback",
        )
        production = repository.get_alias(spec.model_name, ModelAlias.PRODUCTION)
        assert production.version == decision.to_version == "1.0.0"
        assert production.monitoring_config["backtest_status"] == "PASSED"
        assert (
            production.monitoring_config["backtest_receipt_id"]
            == decision.backtest_receipt_id
            == approved.receipt_id
        )
        assert (
            production.dataset_snapshot_id
            == decision.dataset_snapshot_id
            == approved.dataset_snapshot_id
        )
        # Both sides of the completed rollback stay closed to retraining.
        for version in ("1.0.0", "1.1.0"):
            refuse_retraining(version)
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_release_during_training_keeps_the_released_receipt(
    tmp_path: Path, durable: bool
) -> None:
    """The version is released after training started and before it is rejected."""
    spec = MODEL_SPECS["forecastops"]
    loaded = _loaded(_raw_forecast_rows(200))
    engine, service = _release_backend(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        prepare_candidate(
            service, "1.0.0", decision_policy=default_model_performance_drift_policy()
        )
        approved = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")

        def release_then_fit(**kwargs: Any) -> Any:
            _request_isolated_release(
                service,
                version="1.0.0",
                release_type=ReleaseType.FULL,
                rollback_target="1.0.0",
                approval_id="approval-concurrent",
            )
            return _estimator_trainer(factor=2.0)(**kwargs)

        with pytest.raises(ModelTrainingConfigurationError, match="already released"):
            _policy_application(service, loaded, regression_trainer=release_then_fit).train(
                spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin="simulated"
            )
        assert service.repository.get_backtest_receipt(spec.model_name, "1.0.0") == approved
    finally:
        if engine is not None:
            engine.close()


class _InterleavingTransport(FakeGcsTransport):
    """Run one action while the first artifact of a kind is being verified."""

    def __init__(self, kind: str, action: Callable[[], None]) -> None:
        super().__init__()
        self.kind = kind
        self.action: Callable[[], None] | None = action

    def head(self, *, bucket: str, key: str) -> GcsObject | None:
        if self.action is not None and self.kind in key:
            action, self.action = self.action, None
            action()
        return super().head(bucket=bucket, key=key)


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_release_inside_the_pipeline_keeps_the_approved_and_rollback_evidence(
    tmp_path: Path, durable: bool
) -> None:
    """The pipeline writes a receipt itself, after the last check made before it."""
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    loaded = _loaded(_constant_store_rows())
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(
                service, version, decision_policy=default_model_performance_drift_policy()
            )
        approved = repository.get_backtest_receipt(spec.model_name, "1.0.0")
        released: list[tuple[Any, ...]] = []

        def evidence() -> tuple[Any, ...]:
            return (
                repository.get_model_version(spec.model_name, "1.0.0"),
                repository.get_model_card(spec.model_name, "1.0.0"),
                repository.get_backtest_receipt(spec.model_name, "1.0.0"),
            )

        def release() -> None:
            _request_isolated_release(
                service,
                version="1.0.0",
                release_type=ReleaseType.FULL,
                rollback_target="1.0.0",
                approval_id="approval-concurrent",
            )
            released.append(evidence())

        application = _policy_application(service, loaded)
        application.artifact_store = GcsArtifactStore(
            "gs://oday-model-artifacts/production",
            _InterleavingTransport("validation_report", release),
        )
        with pytest.raises(ModelTrainingConfigurationError, match="already released"):
            application.train(spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin="simulated")
        assert released == [evidence()]
        assert repository.get_backtest_receipt(spec.model_name, "1.0.0") == approved
        # The refused run left no second receipt behind, not even by its id.
        assert [
            receipt.receipt_id
            for receipt in repository.list_backtest_receipts(spec.model_name)
            if receipt.model_version == "1.0.0"
        ] == [approved.receipt_id]

        # The version still works as the rollback target it was approved as.
        _request_isolated_release(
            service,
            version="1.1.0",
            release_type=ReleaseType.FULL,
            rollback_target="1.0.0",
            approval_id="approval-next",
        )
        decision = _request_isolated_release(
            service,
            version="1.1.0",
            release_type=ReleaseType.ROLLBACK,
            rollback_target="1.0.0",
            approval_id="approval-rollback",
        )
        production = repository.get_alias(spec.model_name, ModelAlias.PRODUCTION)
        assert production.version == decision.to_version == "1.0.0"
        assert production.monitoring_config["backtest_status"] == "PASSED"
        assert (
            production.monitoring_config["backtest_receipt_id"]
            == decision.backtest_receipt_id
            == approved.receipt_id
        )
        assert (
            production.dataset_snapshot_id
            == decision.dataset_snapshot_id
            == approved.dataset_snapshot_id
        )
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_candidate_registration_excludes_a_concurrent_release(
    tmp_path: Path, durable: bool
) -> None:
    """No release may start between the last check and the registered version."""
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    loaded = _loaded(_stationary_forecast_rows())
    engine, service = _release_backend(tmp_path, durable)
    entered = Event()
    entered_during_registration: list[bool] = []

    def release() -> None:
        with service.repository.release_recovery_guard(spec.model_name):
            entered.set()

    other_worker = Thread(target=release, daemon=True)
    register = service.register_model_version

    def observed_register(**kwargs: Any) -> Any:
        other_worker.start()
        entered_during_registration.append(entered.wait(timeout=0.5))
        return register(**kwargs)

    service.register_model_version = observed_register
    try:
        result = _policy_application(service, loaded).train(
            spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin="simulated"
        )
        assert entered_during_registration == [False]
        other_worker.join(timeout=10)
        assert entered.is_set()
        receipt = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")
        assert receipt.passed and receipt.receipt_id == result.backtest_receipt_id
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize(
    "release_type", [ReleaseType.FULL, ReleaseType.CANARY], ids=["full", "canary"]
)
def test_failed_retraining_between_gate_and_release_guard_blocks_the_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    durable: bool,
    release_type: ReleaseType,
) -> None:
    """1.1.0 passes the first gate check; a retrain records FAILED before the guard."""
    spec = MODEL_SPECS["forecastops"]
    policy = default_model_performance_drift_policy()
    loaded = _loaded(_raw_forecast_rows(80))
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(service, version, decision_policy=policy)
        _request_isolated_release(
            service,
            version="1.0.0",
            release_type=ReleaseType.FULL,
            rollback_target="1.0.0",
            approval_id="approval-1.0.0",
        )
        approved = repository.get_backtest_receipt(spec.model_name, "1.0.0")
        passed = repository.get_backtest_receipt(spec.model_name, "1.1.0")
        assert approved.passed and passed.passed
        candidate_before = repository.get_model_version(spec.model_name, "1.1.0")
        failed: list[Any] = []
        guard = repository.release_guard

        @contextmanager
        def retrain_then_guard(model_name: str, **kwargs: Any) -> Any:
            # request_release has already admitted 1.1.0 on its PASSED receipt.
            if not failed:
                with pytest.raises(ModelReadyDataError, match="clean rows are below minimum 90"):
                    _policy_application(service, loaded).train(
                        spec=spec, version="1.1.0", bounds=loaded.bounds, data_origin="simulated"
                    )
                failed.append(repository.get_backtest_receipt(spec.model_name, "1.1.0"))
            with guard(model_name, **kwargs) as revision:
                yield revision

        monkeypatch.setattr(repository, "release_guard", retrain_then_guard)
        with pytest.raises(LearningHubError) as refused:
            _request_isolated_release(
                service,
                version="1.1.0",
                release_type=release_type,
                rollback_target="1.0.0",
                approval_id=f"approval-1.1.0-{release_type.value}",
            )
        monkeypatch.setattr(repository, "release_guard", guard)

        # The interleaving happened: the FAILED receipt replaced the passing one.
        assert len(failed) == 1
        assert failed[0].status is ValidationStatus.FAILED
        assert failed[0].receipt_id != passed.receipt_id
        assert repository.get_backtest_receipt(spec.model_name, "1.1.0") == failed[0]
        chain = [refused.value, refused.value.__cause__]
        assert any("backtest gate failed" in str(error) for error in chain)
        assert any("clean rows are below minimum 90" in str(error) for error in chain)

        # Nothing was promoted: production, canary and the candidate are unchanged.
        production = repository.get_alias(spec.model_name, ModelAlias.PRODUCTION)
        assert production.version == "1.0.0"
        assert production.monitoring_config["backtest_receipt_id"] == approved.receipt_id
        assert repository.get_alias(spec.model_name, ModelAlias.CANARY) is None
        assert repository.get_model_version(spec.model_name, "1.1.0").stage is (
            candidate_before.stage
        )
        assert repository.get_backtest_receipt(spec.model_name, "1.0.0") == approved

        # A new passing backtest of the registered 1.1.0 lets it ship; rolling
        # it back to 1.0.0 must still bind the original approved receipt.
        repassed = service.evaluate_backtest(
            model_name=spec.model_name,
            model_version="1.1.0",
            dataset_snapshot_id=passed.dataset_snapshot_id,
            code_version=passed.code_version,
            metrics=passed.metrics,
            baseline_metrics=passed.baseline_metrics,
            thresholds=passed.thresholds,
            decision_policy=policy,
            calibration_summary=passed.calibration_summary,
        )
        assert repassed.passed and repassed.receipt_id not in {
            passed.receipt_id,
            failed[0].receipt_id,
        }
        _request_isolated_release(
            service,
            version="1.1.0",
            release_type=ReleaseType.FULL,
            rollback_target="1.0.0",
            approval_id="approval-1.1.0-retested",
        )
        assert repository.get_alias(spec.model_name, ModelAlias.PRODUCTION).version == "1.1.0"
        decision = _request_isolated_release(
            service,
            version="1.1.0",
            release_type=ReleaseType.ROLLBACK,
            rollback_target="1.0.0",
            approval_id="approval-rollback",
        )
        production = repository.get_alias(spec.model_name, ModelAlias.PRODUCTION)
        assert production.version == decision.to_version == "1.0.0"
        assert production.monitoring_config["backtest_status"] == "PASSED"
        assert (
            production.monitoring_config["backtest_receipt_id"]
            == decision.backtest_receipt_id
            == approved.receipt_id
        )
        assert (
            production.dataset_snapshot_id
            == decision.dataset_snapshot_id
            == approved.dataset_snapshot_id
        )
    finally:
        if engine is not None:
            engine.close()


class _LosingTransport(FakeGcsTransport):
    """Accept uploads but lose every object of one artifact kind."""

    def __init__(self, lost_kind: str) -> None:
        super().__init__()
        self.lost_kind = lost_kind

    def head(self, *, bucket: str, key: str) -> GcsObject | None:
        return None if self.lost_kind in key else super().head(bucket=bucket, key=key)


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize(
    ("rows", "lost_kind", "rule_names", "reasons", "temporal_passed"),
    [
        pytest.param(
            [{**row, "daily_net_revenue": 0.0} for row in _raw_forecast_rows(200)],
            "temporal_validation",
            {"backtest:temporal_validation", "backtest:evidence_storage"},
            ("zero actual denominator", "evidence could not be stored"),
            False,
            id="rejected-temporal-report",
        ),
        pytest.param(
            _stationary_forecast_rows(),
            "temporal_validation",
            {"backtest:evidence_storage"},
            ("evidence could not be stored",),
            True,
            id="passing-temporal-report",
        ),
        pytest.param(
            _stationary_forecast_rows(),
            "validation_report",
            {"backtest:full_dataset_training"},
            ("full-dataset training failed",),
            True,
            id="pipeline-validation-report",
        ),
        pytest.param(
            # The pipeline already rejected the out-of-fold score when its own
            # report is lost; that reason has to survive the storage failure.
            _constant_store_rows(),
            "backtest_report",
            {
                "backtest:normalized_mae",
                "backtest:full_dataset_training",
            },
            ("normalized_mae", "full-dataset training failed"),
            True,
            id="pipeline-backtest-report",
        ),
    ],
)
def test_lost_report_never_leaves_the_previous_receipt_in_force(
    tmp_path: Path,
    durable: bool,
    rows: list[dict[str, Any]],
    lost_kind: str,
    rule_names: set[str],
    reasons: tuple[str, ...],
    temporal_passed: bool,
) -> None:
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    policy = default_model_performance_drift_policy()
    loaded = _loaded(rows)
    engine, service = _release_backend(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(service, version, decision_policy=policy)
        _request_isolated_release(
            service,
            version="1.0.0",
            release_type=ReleaseType.FULL,
            rollback_target="1.0.0",
            approval_id="approval-good",
        )
        previous = service.repository.get_backtest_receipt(spec.model_name, "1.1.0")
        assert previous.passed

        application = _policy_application(service, loaded)
        application.artifact_store = GcsArtifactStore(
            "gs://oday-model-artifacts/production", _LosingTransport(lost_kind)
        )
        with pytest.raises(ModelReadyDataError) as failed:
            application.train(spec=spec, version="1.1.0", bounds=loaded.bounds, data_origin="simulated")
        assert all(reason in str(failed.value) for reason in reasons)

        receipt = service.repository.get_backtest_receipt(spec.model_name, "1.1.0")
        assert receipt.status is ValidationStatus.FAILED
        assert receipt.dataset_snapshot_id != previous.dataset_snapshot_id
        assert {failure.rule_name for failure in receipt.failed_rules} >= rule_names
        assert receipt.calibration_summary["temporal_validation"]["passed"] is temporal_passed
        assert receipt.metrics["mae"] >= 0.0
        if lost_kind == "temporal_validation":
            # An unverified upload is never cited as the receipt's report.
            assert receipt.report_artifact_uri is None
            assert receipt.report_sha256 is None
        else:
            assert receipt.report_artifact_uri and receipt.report_sha256
        _assert_release_blocked(service, "1.1.0", *reasons)
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_full_dataset_rejection_keeps_the_temporal_evidence(
    tmp_path: Path, durable: bool
) -> None:
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    loaded = _loaded(_constant_store_rows())
    transport = FakeGcsTransport()
    engine, service = _release_backend(tmp_path, durable)
    repository = service.repository
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(
                service, version, decision_policy=default_model_performance_drift_policy()
            )
        _request_isolated_release(
            service,
            version="1.0.0",
            release_type=ReleaseType.FULL,
            rollback_target="1.0.0",
            approval_id="approval-good",
        )
        registered = repository.get_model_version(spec.model_name, "1.1.0")
        application = _policy_application(service, loaded)
        application.artifact_store = GcsArtifactStore(
            "gs://oday-model-artifacts/production", transport
        )
        with pytest.raises(ModelReadyDataError, match="full-dataset validation failed"):
            application.train(spec=spec, version="1.1.0", bounds=loaded.bounds, data_origin="simulated")

        receipt = repository.get_backtest_receipt(spec.model_name, "1.1.0")
        assert receipt.status is ValidationStatus.FAILED
        # The rejection is the grouped out-of-fold score of the unseen store.
        assert receipt.metrics["normalized_mae"] == pytest.approx(1.0)
        assert "backtest:normalized_mae" in {rule.rule_name for rule in receipt.failed_rules}
        evidence = receipt.calibration_summary
        assert evidence["metrics_basis"] == "grouped_out_of_fold_backtest"
        pipeline = repository.get_backtest_receipt_by_id(evidence["pipeline_receipt_id"])
        assert pipeline.receipt_id != receipt.receipt_id
        assert dict(pipeline.metrics) == dict(receipt.metrics)
        # The horizon and cohort scores that did pass stay on the same receipt.
        temporal = evidence["temporal_validation"]
        assert temporal["passed"] is True
        assert [entry["segment_value"] for entry in temporal["segments"]] == ["store-1", "store-2"]
        assert [entry["horizon_weeks"] for entry in temporal["horizons"]] == [4, 8, 12, 24]
        assert set(receipt.horizon_metrics) == {"4"}
        bucket, key = receipt.report_artifact_uri.removeprefix("gs://").split("/", 1)
        report = transport.download(bucket=bucket, key=key)
        assert compute_content_digest(report) == receipt.report_sha256
        assert json.loads(report)["passed"] is True

        # Nothing was registered for the rejected run and it cannot be released.
        assert repository.get_model_version(spec.model_name, "1.1.0") == registered
        _assert_release_blocked(service, "1.1.0", "normalized_mae")
    finally:
        if engine is not None:
            engine.close()


def test_registration_failure_does_not_leave_a_passing_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    loaded = _loaded(_stationary_forecast_rows())
    service = LearningHubService(repository=InMemoryLearningHubRepository())

    def unavailable(_model_version: Any) -> Any:
        raise ConnectionError("registry is unreachable")

    monkeypatch.setattr(service.registry, "register_model_version", unavailable)
    with pytest.raises(ModelReadyDataError, match="candidate could not be registered"):
        _policy_application(service, loaded).train(
            spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin="simulated"
        )
    receipt = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")
    assert receipt.status is ValidationStatus.FAILED
    assert [rule.rule_name for rule in receipt.failed_rules] == ["backtest:candidate_registration"]
    evaluated = service.repository.get_backtest_receipt_by_id(
        receipt.calibration_summary["pipeline_receipt_id"]
    )
    assert evaluated.passed
    assert service.repository.get_model_version(spec.model_name, "1.0.0") is None


@pytest.mark.parametrize(
    ("failing_fit", "rule_name", "reason"),
    [
        (1, "backtest:temporal_validation", "temporal validation could not be evaluated"),
        (2, "backtest:full_dataset_training", "full-dataset training failed"),
    ],
    ids=["temporal-fit", "full-dataset-fit"],
)
def test_survival_fit_failure_leaves_a_failed_receipt(
    monkeypatch: pytest.MonkeyPatch, failing_fit: int, rule_name: str, reason: str
) -> None:
    fits = 0

    class UnstableAdapter:
        training_metadata: dict[str, Any] = {}

        def __init__(self, **_kwargs: Any) -> None:
            self.mean = 0.0

        def fit(self, records: Any) -> Any:
            nonlocal fits
            fits += 1
            if fits == failing_fit:
                raise RuntimeError("partial likelihood did not converge")
            self.mean = sum(record.duration_days for record in records) / len(records)
            return self

        def predict(self, _features: dict[str, float]) -> Any:
            return SimpleNamespace(expected_days=self.mean)

    monkeypatch.setattr(
        "product_ops.modeling.release.LifelinesLiquiditySurvivalAdapter", UnstableAdapter
    )
    spec = MODEL_SPECS["avm-liquidity"]
    loaded = replace(
        _loaded(_raw_liquidity_rows()), relation=spec.relation, query_sha256="b" * 64
    )
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    with pytest.raises(ModelReadyDataError, match=reason):
        _policy_application(service, loaded).train(
            spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin="simulated"
        )
    receipt = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")
    assert receipt.status is ValidationStatus.FAILED
    assert [failure.rule_name for failure in receipt.failed_rules] == [rule_name]
    assert "did not converge" in receipt.failed_rules[0].message
    assert service.repository.get_model_version(spec.model_name, "1.0.0") is None


def test_production_loader_propagates_measured_sample_quality_and_confidence(
    tmp_path: Path,
) -> None:
    """Measured quality and confidence flow from SQL view -> snapshot -> receipt across restart."""
    pytest.importorskip("lightgbm")
    spec = MODEL_SPECS["forecastops"]
    assert "data_quality_score" in spec.required_columns
    assert "confidence" in spec.required_columns
    view_rows = [
        {**row, "data_quality_score": 0.4, "confidence": 0.55}
        for row in _stationary_forecast_rows()
    ]

    class ProjectingClient(FakeQueryClient):
        def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            rows = super().query(sql, params)
            if not sql.startswith("SELECT view_name"):
                return rows
            selected = sql.removeprefix("SELECT ").split(" FROM ", 1)[0].split(", ")
            return [{name: row[name] for name in selected} for row in rows]

    client = ProjectingClient(columns=spec.required_columns, rows=view_rows)
    source = PostgresModelReadySource(client)
    bounds = DataBounds(
        datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC), 1000
    )
    db_path = tmp_path / "quality-propagation.db"
    engine, service = _release_backend(tmp_path, True)
    try:
        application = _policy_application(service, _loaded(view_rows))
        application.source = source
        result = application.train(spec=spec, version="3.0.0", bounds=bounds, data_origin="simulated")
    finally:
        engine.close()

    load_sql = client.load_calls[-1][0]
    assert "data_quality_score" in load_sql
    assert "confidence" in load_sql

    # Reopen durable store to verify persisted readback.
    reopened_engine = SqliteEngine(str(tmp_path / "release.db"))
    try:
        reopened_repo = DurableLearningHubRepository(SqliteDocumentStore(reopened_engine))
        receipt = reopened_repo.get_backtest_receipt(spec.model_name, "3.0.0")
        assert receipt is not None
        assert receipt.calibration_summary["sample_quality"] == {
            "source_field": "data_quality_score",
            "row_count": 400,
            "measured_row_count": 400,
            "unmeasured_row_count": 0,
            "minimum_measured_score": 0.4,
            "unavailable_reason": None,
            "confidence_measured_row_count": 400,
            "confidence_unmeasured_row_count": 0,
            "minimum_measured_confidence": 0.55,
            "confidence_unavailable_reason": None,
        }
        snapshot = reopened_repo.get_dataset_snapshot(result.dataset_snapshot_id)
        assert snapshot is not None
        assert {record.data_quality_score for record in snapshot.records} == {0.4}
        assert {record.confidence for record in snapshot.records} == {0.55}
    finally:
        reopened_engine.close()

    # Zero is a valid measured value and must never be coerced to 1.0 or None.
    zero_rows = [
        {**row, "data_quality_score": 0.0, "confidence": 0.0}
        for row in _raw_forecast_rows(120)
    ]
    zero_prepared = prepare_model_rows(spec, _loaded(zero_rows))
    assert zero_prepared[0].mapping["data_quality_score"] == 0.0
    assert zero_prepared[0].mapping["confidence"] == 0.0
    del db_path

def _simulated_training_case(model_key: str) -> tuple[Any, LoadedModelReadyRows]:
    """Isolated generated rows of one training path that the approved policy accepts."""
    spec = MODEL_SPECS[model_key]
    if model_key == "forecastops":
        return spec, _loaded(_stationary_forecast_rows())
    # The real estimator cannot fit constant features, and the approved policy wants
    # it to beat the training mean, so the listing age has to explain the duration.
    rows = []
    for index, row in enumerate(_raw_liquidity_rows()):
        days = 1 + index * 7 % 20
        settled = row["observation_date"] + timedelta(days=days)
        rows.append(
            {
                **row,
                "tenant_id": str(index // 2 % 2 + 1),
                "duration_days": float(days),
                "settlement_date": settled if row["sold"] else None,
                "rent_per_ping": 2500.0 + index * 37 % 101,
                "area_ping": 30.0 + index * 17 % 23,
                "frontage_m": 5.0 + index * 7 % 5,
                "price_to_gm": 10.0 + index * 11 % 13,
                "listing_age_days": 15.0 + 2.0 * days,
            }
        )
    return spec, replace(_loaded(rows), relation=spec.relation, query_sha256="b" * 64)


@pytest.mark.parametrize("data_origin", ["simulated", "real"])
@pytest.mark.parametrize("model_key", ["forecastops", "avm-liquidity"])
def test_candidate_states_its_data_origin_on_every_training_surface(
    model_key: str, data_origin: str
) -> None:
    spec, loaded = _simulated_training_case(model_key)
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    application = _policy_application(service, loaded)

    result = application.train(
        spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin=data_origin
    )

    label = data_origin.upper()
    repository = service.repository
    registered = repository.get_model_version(spec.model_name, "1.0.0")
    card = repository.get_model_card(spec.model_name, "1.0.0")
    receipt = repository.get_backtest_receipt(spec.model_name, "1.0.0")
    snapshot_artifact, = [
        record
        for record in application.artifact_store.list_artifacts_for_version(
            spec.model_name, "1.0.0"
        )
        if record.kind == "dataset_snapshot"
    ]
    assert result.to_dict()["data_origin"] == label
    assert registered.monitoring_config["data_origin"] == label
    assert snapshot_artifact.metadata["data_origin"] == label
    assert receipt.passed
    assert receipt.calibration_summary["data_origin"] == label
    simulated_limits = [text for text in card.limitations if "SIMULATED" in text]
    if data_origin == "simulated":
        limit, = simulated_limits
        assert "validated only on simulated data" in limit
    else:
        surfaces = [
            result.to_dict(),
            registered.to_dict(),
            card.to_dict(),
            receipt.to_dict(),
            snapshot_artifact.to_dict(),
        ]
        assert "SIMULATED" not in json.dumps(surfaces, default=str).upper()


@pytest.mark.parametrize("model_key", ["forecastops", "avm-liquidity"])
def test_rejected_training_receipt_states_its_data_origin(model_key: str) -> None:
    spec, loaded = _simulated_training_case(model_key)
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    unmeasured = replace(
        loaded, rows=({**loaded.rows[0], "data_quality_score": None}, *loaded.rows[1:])
    )
    for data_origin in ("simulated", "real"):
        with pytest.raises(DatasetQualityAdmissionError):
            _policy_application(service, unmeasured).train(
                spec=spec, version="1.0.0", bounds=loaded.bounds, data_origin=data_origin
            )
        receipt = service.repository.get_backtest_receipt(spec.model_name, "1.0.0")
        assert receipt.status is ValidationStatus.FAILED
        assert receipt.calibration_summary["data_origin"] == data_origin.upper()


@pytest.mark.parametrize(
    "origin",
    [{}, *({"data_origin": value} for value in (None, "", "SIMULATED", "synthetic", "real "))],
    ids=["missing", "none", "empty", "wrong-case", "unknown", "padded"],
)
def test_training_without_a_valid_data_origin_touches_nothing(origin: dict[str, Any]) -> None:
    spec, loaded = _simulated_training_case("forecastops")

    def untouchable(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("training must stop before any read or write")

    class Untouchable:
        __getattr__ = untouchable

    application = BoundedModelTrainingRelease(
        source=Untouchable(),
        service=Untouchable(),
        artifact_store=Untouchable(),
        git_sha="abc1234",
        actor="ml-training-operator",
        decision_policy_repository=Untouchable(),
    )
    with pytest.raises((TypeError, ModelTrainingConfigurationError), match="data_origin"):
        application.train(spec=spec, version="1.0.0", bounds=loaded.bounds, **origin)


_TRAIN_ARGV = (
    "train", "--model", "forecastops", "--version", "1.0.0",
    "--start", "2026-01-01T00:00:00Z", "--end", "2026-07-01T00:00:00Z",
)


@pytest.mark.parametrize(
    "origin", [(), ("--data-origin", "synthetic")], ids=["missing", "unknown"]
)
def test_train_cli_requires_a_valid_data_origin_before_opening_resources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], origin: tuple[str, ...]
) -> None:
    _production_env(monkeypatch)
    opened: list[Any] = []
    with pytest.raises(SystemExit) as stopped:
        release_main([*_TRAIN_ARGV, *origin], resource_builder=opened.append)
    assert stopped.value.code == 2
    assert "--data-origin" in capsys.readouterr().err
    assert opened == []


@pytest.mark.parametrize("data_origin", ["simulated", "real"])
def test_train_cli_hands_over_and_prints_the_declared_data_origin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], data_origin: str
) -> None:
    _, loaded = _simulated_training_case("forecastops")
    # Built first: the isolated registry must not pick up the remote URI below.
    service = LearningHubService(repository=InMemoryLearningHubRepository())
    resources = SimpleNamespace(
        application=_policy_application(service, loaded), close=lambda: None
    )
    _production_env(monkeypatch)
    code = release_main(
        [*_TRAIN_ARGV, "--data-origin", data_origin], resource_builder=lambda _settings: resources
    )
    output = capsys.readouterr()
    assert code == 0, output.err
    assert json.loads(output.out)["data_origin"] == data_origin.upper()


@pytest.mark.parametrize("quality_field", ["data_quality_score", "confidence"])
@pytest.mark.parametrize("invalid", [False, True], ids=["missing", "invalid"])
def test_preparation_failure_invalidates_previous_passed_unreleased_candidate(
    tmp_path: Path, quality_field: str, invalid: bool,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    engine, service = _release_backend(tmp_path, True)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        candidate = prepare_candidate(service, "1.0.0")
        previous = service.repository.get_backtest_receipt(spec.model_name, candidate.version)
        assert previous.passed
        assert candidate.stage is ModelStage.DEV
        rows = _raw_forecast_rows(200)
        rows[0][quality_field] = "not-a-score" if invalid else None
        loaded = _loaded(rows)
        with pytest.raises((DatasetQualityAdmissionError, ModelReadyDataError)):
            _policy_application(service, loaded).train(
                spec=spec, version=candidate.version, bounds=loaded.bounds, data_origin="simulated",
            )
        failed = service.repository.get_backtest_receipt(spec.model_name, candidate.version)
        assert failed.status is ValidationStatus.FAILED
        assert failed.receipt_id != previous.receipt_id
        assert failed.metrics == {}
        assert failed.calibration_summary["metrics_basis"] == "not_evaluated"
        assert quality_field in failed.failed_rules[0].message
        assert service.repository.get_model_version(spec.model_name, candidate.version) == candidate
    finally:
        engine.close()

    reopened = SqliteEngine(str(tmp_path / "release.db"))
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(reopened))
        reader = LearningHubService(repository=repository, audit_log=DurableAuditLog(reopened))
        for release_type in (ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL):
            with pytest.raises(LearningHubError, match="backtest gate failed"):
                _request_isolated_release(
                    reader, version=candidate.version, release_type=release_type,
                    rollback_target=candidate.version, approval_id=f"missing-{release_type.value}",
                )
        # Even #2002 automated-validation-gate SHADOW must fail when the latest receipt is FAILED.
        card = repository.get_model_card(spec.model_name, candidate.version)
        repository.save_model_card(
            replace(
                card,
                approvals=tuple(card.approvals)
                + (
                    ModelCardApproval(
                        approver="ml-training-operator",
                        role="automated-validation-gate",
                    ),
                ),
            )
        )
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            reader.request_release(
                model_name=spec.model_name,
                version=candidate.version,
                release_type=ReleaseType.SHADOW,
                reason="isolated auto-gate shadow release test",
                approval_id="missing-shadow-auto-gate",
                rollback_target=None,
                monitoring_window="48h",
                success_criteria=("low error",),
                fail_criteria=("drift",),
                affected_modules=("forecastops",),
                requested_by="ml-training-operator",
                approved_by="ml-training-operator",
                expected_release_revision=repository.get_release_revision(spec.model_name),
                idempotency_key="missing-shadow-auto-gate",
            )
        assert all(repository.get_alias(spec.model_name, alias) is None for alias in ModelAlias)
    finally:
        reopened.close()


@pytest.mark.parametrize("quality_field", ["data_quality_score", "confidence"])
def test_promote_shadow_rejects_failed_retrain_and_preserves_qualified_auto_gate(
    quality_field: str,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    repository = application.service.repository
    policy = default_model_performance_drift_policy()
    failed_version = "2026.07.24.shadow-failed"
    _register_promotable_candidate(application, failed_version)
    mv = repository.get_model_version(spec.model_name, failed_version)
    application.service.evaluate_backtest(
        model_name=spec.model_name,
        model_version=failed_version,
        dataset_snapshot_id=mv.dataset_snapshot_id,
        code_version=mv.git_sha,
        metrics={"normalized_mae": 0.11, "p80_coverage": 0.82},
        baseline_metrics={"normalized_mae": 0.15, "p80_coverage": 0.78},
        decision_policy=policy,
    )
    rows = _raw_forecast_rows(200)
    rows[0][quality_field] = None
    with pytest.raises((DatasetQualityAdmissionError, ModelReadyDataError)):
        _policy_application(application.service, _loaded(rows)).train(
            spec=spec, version=failed_version, bounds=DataBounds(
                datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC), 1000
            ),
            data_origin="simulated",
        )
    assert repository.get_backtest_receipt(spec.model_name, failed_version).status is ValidationStatus.FAILED
    approvals_before = repository.get_model_card(spec.model_name, failed_version).approvals

    with pytest.raises(LearningHubError, match="backtest gate failed"):
        application.promote(
            spec=spec,
            version=failed_version,
            approval_payload=_approval(
                model_version=failed_version,
                release_type="shadow",
                role="automated-validation-gate",
                approver="ml-training-operator",
            ),
            rollback_target=None,
        )
    assert repository.get_model_card(spec.model_name, failed_version).approvals == approvals_before
    assert repository.get_alias(spec.model_name, ModelAlias.SHADOW) is None

    # A separate qualified version still succeeds for SHADOW with automated-validation-gate.
    good_version = "2026.07.25.shadow-ok"
    _register_promotable_candidate(application, good_version)
    good_mv = repository.get_model_version(spec.model_name, good_version)
    application.service.evaluate_backtest(
        model_name=spec.model_name,
        model_version=good_version,
        dataset_snapshot_id=good_mv.dataset_snapshot_id,
        code_version=good_mv.git_sha,
        metrics={"normalized_mae": 0.11, "p80_coverage": 0.82},
        baseline_metrics={"normalized_mae": 0.15, "p80_coverage": 0.78},
        decision_policy=policy,
    )
    promoted = application.promote(
        spec=spec,
        version=good_version,
        approval_payload=_approval(
            approval_id="MRB-2026-0099",
            model_version=good_version,
            release_type="shadow",
            role="automated-validation-gate",
            approver="ml-training-operator",
        ),
        rollback_target=None,
    )
    assert promoted["status"] == "promoted"
    assert repository.get_alias(spec.model_name, ModelAlias.SHADOW).version == good_version


@pytest.mark.parametrize("quality_field", ["data_quality_score", "confidence"])
@pytest.mark.parametrize("mode", ["none", "omitted", "partial_none"])
def test_missing_quality_or_confidence_stays_unknown_and_is_rejected_at_admission(
    quality_field: str,
    mode: str,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    rows = _raw_forecast_rows(200)
    if mode == "none":
        for row in rows:
            row[quality_field] = None
    elif mode == "omitted":
        for row in rows:
            row.pop(quality_field, None)
    else:
        rows[0][quality_field] = None
    loaded = _loaded(rows)
    prepared = prepare_model_rows(spec, loaded)
    if mode == "partial_none":
        assert any(row.mapping[quality_field] is None for row in prepared)
    else:
        assert {row.mapping[quality_field] for row in prepared} == {None}

    service = LearningHubService(repository=InMemoryLearningHubRepository())
    application = _policy_application(service, loaded)
    with pytest.raises(DatasetQualityAdmissionError, match=quality_field):
        application.train(spec=spec, version="3.1.0", bounds=loaded.bounds, data_origin="simulated")
    assert service.repository.get_model_version(spec.model_name, "3.1.0") is None
    receipt = service.repository.get_backtest_receipt(spec.model_name, "3.1.0")
    assert receipt.status is ValidationStatus.FAILED
    assert receipt.metrics == {}
    assert receipt.failed_rules[0].rule_name == "backtest:dataset_preparation"
    assert quality_field in receipt.failed_rules[0].message
    assert service.repository._datasets == {}


@pytest.mark.parametrize("quality_field", ["data_quality_score", "confidence"])
@pytest.mark.parametrize("bad_value", [True, False, float("nan"), float("inf"), "not-numeric"])
def test_invalid_quality_or_confidence_values_are_rejected(
    quality_field: str,
    bad_value: Any,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    rows = _raw_forecast_rows(120)
    rows[0][quality_field] = bad_value
    with pytest.raises(ModelReadyDataError, match=f"{quality_field} must be a finite numeric score"):
        prepare_model_rows(spec, _loaded(rows))


@pytest.mark.parametrize("missing_column", ["data_quality_score", "confidence"])
def test_model_ready_source_rejects_view_missing_quality_columns(missing_column: str) -> None:
    spec = MODEL_SPECS["forecastops"]
    columns = tuple(name for name in spec.required_columns if name != missing_column)
    source = PostgresModelReadySource(
        FakeQueryClient(
            columns=columns,
            rows=_raw_forecast_rows(4),
            contract_version=spec.expected_view_version,
        )
    )
    inventory = source.inventory(spec)
    assert not inventory.ready
    assert inventory.blocked_reason == "MODEL_READY_COLUMNS_MISSING"
    assert missing_column in inventory.missing_columns
    bounds = DataBounds(
        datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC), 10
    )
    with pytest.raises(ModelReadyDataError, match="MODEL_READY_COLUMNS_MISSING"):
        source.load(spec, bounds)


def test_promote_shadow_allows_automated_validation_gate_while_prod_rejects_it() -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    repository = application.service.repository
    version = "2026.07.24.shadow"
    _register_promotable_candidate(application, version)

    # Human-role shadow self-review stays rejected.
    with pytest.raises(ModelTrainingConfigurationError, match="self-review"):
        application.promote(
            spec=spec,
            version=version,
            approval_payload=_approval(
                model_version=version,
                release_type="shadow",
                approver="ml-training-operator",
            ),
            rollback_target=None,
        )

    # Tier 2 CANARY/FULL reject automated-validation-gate even with a distinct approver,
    # and still reject self-review.
    for prod_type in ("canary", "full"):
        with pytest.raises(ModelTrainingConfigurationError, match="self-review"):
            application.promote(
                spec=spec,
                version=version,
                approval_payload=_approval(
                    model_version=version,
                    release_type=prod_type,
                    role="automated-validation-gate",
                    approver="ml-training-operator",
                ),
                rollback_target=version,
            )
        with pytest.raises(ModelTrainingConfigurationError, match="model-review-board or model-risk-owner"):
            application.promote(
                spec=spec,
                version=version,
                approval_payload=_approval(
                    model_version=version,
                    release_type=prod_type,
                    role="automated-validation-gate",
                    approver="auto-gate-bot",
                ),
                rollback_target=version,
            )

    # Tier 1 SHADOW with automated-validation-gate succeeds end-to-end.
    promoted = application.promote(
        spec=spec,
        version=version,
        approval_payload=_approval(
            model_version=version,
            release_type="shadow",
            role="automated-validation-gate",
            approver="ml-training-operator",
        ),
        rollback_target=None,
    )
    assert promoted["status"] == "promoted"
    assert promoted["release_type"] == "SHADOW"
    assert repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.SHADOW).version == version


def test_promotion_approval_is_version_bound_and_prohibits_self_review() -> None:
    approval = require_approval_document(
        _approval(),
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        requested_by="ml-training-operator",
    )
    assert approval["approval_id"] == "MRB-2026-0017"
    with pytest.raises(ModelTrainingConfigurationError, match="self-review"):
        require_approval_document(
            _approval(approver="ml-training-operator"),
            model_name="forecast_revenue_interval",
            version="2026.07.24.1",
            requested_by="ml-training-operator",
        )
    with pytest.raises(ModelTrainingConfigurationError, match="does not bind"):
        require_approval_document(
            _approval(model_version="2026.07.25.1"),
            model_name="forecast_revenue_interval",
            version="2026.07.24.1",
            requested_by="ml-training-operator",
        )
    with pytest.raises(ModelTrainingConfigurationError, match="credential fields"):
        require_approval_document(
            {**_approval(), "access_token": "must-not-be-here"},
            model_name="forecast_revenue_interval",
            version="2026.07.24.1",
            requested_by="ml-training-operator",
        )


def test_shadow_release_allows_automated_validation_gate_while_prod_keeps_strict_review() -> None:
    shadow = require_approval_document(
        _approval(
            release_type="shadow",
            role="automated-validation-gate",
            approver="ml-training-operator",
        ),
        model_name="forecast_revenue_interval",
        version="2026.07.24.1",
        requested_by="ml-training-operator",
    )
    assert shadow["role"] == "automated-validation-gate"
    assert shadow["release_type"] == "shadow"

    # Human-role shadow approvals still prohibit self-review.
    with pytest.raises(ModelTrainingConfigurationError, match="self-review"):
        require_approval_document(
            _approval(release_type="shadow", approver="ml-training-operator"),
            model_name="forecast_revenue_interval",
            version="2026.07.24.1",
            requested_by="ml-training-operator",
        )

    # Tier 2 Production release types keep strict human approval roles.
    for prod_type in ("canary", "full", "rollback"):
        with pytest.raises(ModelTrainingConfigurationError, match="model-review-board or model-risk-owner"):
            require_approval_document(
                _approval(release_type=prod_type, role="automated-validation-gate"),
                model_name="forecast_revenue_interval",
                version="2026.07.24.1",
                requested_by="ml-training-operator",
            )


class _RacedReleaseRepository(InMemoryLearningHubRepository):
    """Serves one stale release revision, as if a concurrent release landed
    between the promotion wrapper's revision read and the release guard."""

    stale_revision_once: int | None = None

    def get_release_revision(self, model_name: str) -> int:
        if self.stale_revision_once is not None:
            stale, self.stale_revision_once = self.stale_revision_once, None
            return stale
        return super().get_release_revision(model_name)


def _promotion_application(
    repository: InMemoryLearningHubRepository | None = None,
    *,
    transport: FakeGcsTransport | None = None,
) -> BoundedModelTrainingRelease:
    service = LearningHubService(repository=repository)
    store = GcsArtifactStore(
        "gs://oday-model-artifacts/production",
        transport if transport is not None else FakeGcsTransport(),
    )
    return BoundedModelTrainingRelease(
        source=SimpleNamespace(),
        service=service,
        artifact_store=store,
        git_sha="abc1234",
        actor="ml-training-operator",
    )


def _register_promotable_candidate(
    application: BoundedModelTrainingRelease,
    version: str,
) -> None:
    service = application.service
    snapshot = service.register_dataset_snapshot(
        dataset_rows(),
        dataset_snapshot_id=f"{DEFAULT_MODEL_NAME}-training-{version}",
    )
    validation = service.validate_candidate(
        model_name=DEFAULT_MODEL_NAME,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=(
            MetricThreshold("w4_smape", max_value=0.12),
            MetricThreshold("p80_coverage", min_value=0.80),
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
    )
    assert validation.passed
    artifact = application.artifact_store.put_artifact(
        model_name=DEFAULT_MODEL_NAME,
        version=version,
        kind="model",
        data=f"trained-model-{version}".encode(),
        metadata={"dataset_snapshot_id": snapshot.dataset_snapshot_id},
    )
    candidate = model_version(version, snapshot.dataset_snapshot_id)._replace(
        artifact_uri=artifact.uri,
        monitoring_config={"artifact_sha256": artifact.content_digest},
    )
    service.register_model_version(
        model_version=candidate,
        model_card=model_card(
            version,
            snapshot.dataset_snapshot_id,
            validation.validation_run_id,
        ),
        validation_run=validation,
    )


def test_promote_first_success_and_identical_replay_share_one_durable_release() -> None:
    spec = MODEL_SPECS["forecastops"]
    assert spec.production_release_enabled
    assert spec.model_name == DEFAULT_MODEL_NAME
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    repository = application.service.repository
    version = "2026.07.24.1"
    _register_promotable_candidate(application, version)
    approval_payload = _approval(model_version=version)

    first = application.promote(
        spec=spec,
        version=version,
        approval_payload=approval_payload,
        rollback_target=None,
    )

    assert first["status"] == "promoted"
    assert first["replayed"] is False
    assert first["release_revision"] == 1
    assert repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.SHADOW).version == version
    sagas = repository.list_release_sagas(DEFAULT_MODEL_NAME)
    assert [saga.state for saga in sagas] == [ReleaseSagaState.COMPLETED]
    approvals_after_first = repository.get_model_card(DEFAULT_MODEL_NAME, version).approvals

    # Identical replay against the normal post-commit repository state: the
    # release revision has already advanced, so only approval-bound saga
    # resolution can return the durable decision instead of a conflict.
    replay = application.promote(
        spec=spec,
        version=version,
        approval_payload=approval_payload,
        rollback_target=None,
    )

    assert replay["status"] == "promoted"
    assert replay["replayed"] is True
    assert replay["release_id"] == first["release_id"]
    assert replay["release_revision"] == first["release_revision"]
    assert replay["approval_sha256"] == first["approval_sha256"]
    assert repository.get_release_revision(DEFAULT_MODEL_NAME) == 1
    assert len(repository.list_release_sagas(DEFAULT_MODEL_NAME)) == 1
    assert len(repository.list_release_decisions()) == 1
    assert repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.SHADOW).version == version
    assert (
        repository.get_model_card(DEFAULT_MODEL_NAME, version).approvals
        == approvals_after_first
    )


def test_promote_rejects_reusing_an_approval_for_a_different_command() -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    version = "2026.07.24.1"
    _register_promotable_candidate(application, version)
    application.promote(
        spec=spec,
        version=version,
        approval_payload=_approval(model_version=version),
        rollback_target=None,
    )
    with pytest.raises(ModelTrainingConfigurationError, match="different release command"):
        application.promote(
            spec=spec,
            version=version,
            approval_payload=_approval(
                model_version=version,
                release_type="canary",
            ),
            rollback_target="2026.07.23.1",
        )


@pytest.mark.parametrize(
    ("field", "mutated_value"),
    (
        ("reason", "Approval reason was changed after commit"),
        ("approver", "different-reviewer"),
        ("approved_at", "2026-07-24T12:00:01Z"),
    ),
)
def test_promote_replay_rejects_post_commit_approval_mutation(
    field: str,
    mutated_value: str,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    version = "2026.07.24.1"
    _register_promotable_candidate(application, version)
    approval = _approval(model_version=version)
    application.promote(
        spec=spec,
        version=version,
        approval_payload=approval,
        rollback_target=None,
    )

    with pytest.raises(ModelTrainingConfigurationError, match="different release command"):
        application.promote(
            spec=spec,
            version=version,
            approval_payload={**approval, field: mutated_value},
            rollback_target=None,
        )


def test_promote_replay_rejects_mutated_persisted_approval_digest() -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    repository = application.service.repository
    version = "2026.07.24.1"
    _register_promotable_candidate(application, version)
    approval = _approval(model_version=version)
    application.promote(
        spec=spec,
        version=version,
        approval_payload=approval,
        rollback_target=None,
    )
    saga = repository.list_release_sagas(DEFAULT_MODEL_NAME)[0]
    repository.save_release_saga(
        saga.evolve(
            command={
                **saga.command,
                "approval_sha256": "sha256:" + "0" * 64,
            }
        )
    )

    with pytest.raises(ModelTrainingConfigurationError, match="different release command"):
        application.promote(
            spec=spec,
            version=version,
            approval_payload=approval,
            rollback_target=None,
        )


def test_promote_incomplete_saga_replay_requires_operator_recovery() -> None:
    spec = MODEL_SPECS["forecastops"]
    application = _promotion_application()
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    version = "2026.07.24.1"
    _register_promotable_candidate(application, version)
    application.promote(
        spec=spec,
        version=version,
        approval_payload=_approval(model_version=version),
        rollback_target=None,
    )
    repository = application.service.repository
    saga = repository.list_release_sagas(DEFAULT_MODEL_NAME)[0]
    repository.save_release_saga(saga.evolve(state=ReleaseSagaState.COMPENSATING))
    with pytest.raises(ModelTrainingConfigurationError, match="operator recovery"):
        application.promote(
            spec=spec,
            version=version,
            approval_payload=_approval(model_version=version),
            rollback_target=None,
        )


def test_promote_rejects_stale_release_revision_without_mutation() -> None:
    spec = MODEL_SPECS["forecastops"]
    repository = _RacedReleaseRepository()
    application = _promotion_application(repository)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    first_version = "2026.07.24.1"
    _register_promotable_candidate(application, first_version)
    application.promote(
        spec=spec,
        version=first_version,
        approval_payload=_approval(model_version=first_version),
        rollback_target=None,
    )
    assert repository.get_release_revision(DEFAULT_MODEL_NAME) == 1

    second_version = "2026.07.25.1"
    _register_promotable_candidate(application, second_version)
    repository.stale_revision_once = 0
    with pytest.raises(LearningHubConflictError, match="release revision conflict"):
        application.promote(
            spec=spec,
            version=second_version,
            approval_payload=_approval(
                approval_id="MRB-2026-0018",
                model_version=second_version,
            ),
            rollback_target=None,
        )

    assert repository.get_release_revision(DEFAULT_MODEL_NAME) == 1
    assert repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.SHADOW).version == first_version
    assert repository.get_alias(DEFAULT_MODEL_NAME, ModelAlias.PRODUCTION) is None
    sagas = repository.list_release_sagas(DEFAULT_MODEL_NAME)
    assert len(sagas) == 1
    assert sagas[0].command["version"] == first_version


def test_listing_property_avm_production_promotion_is_explicitly_blocked() -> None:
    application = BoundedModelTrainingRelease.__new__(
        BoundedModelTrainingRelease
    )
    spec = MODEL_SPECS["listing_property_avm"]

    assert not spec.production_release_enabled
    assert (
        spec.production_block_reason
        == "NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE"
    )
    with pytest.raises(
        ModelTrainingConfigurationError,
        match="NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE",
    ):
        application.promote(
            spec=spec,
            version="2026.07.26.1",
            approval_payload=_approval(
                model_name="listing_property_avm",
                model_version="2026.07.26.1",
                release_type="full",
            ),
            rollback_target="2026.07.25.1",
        )


@pytest.mark.parametrize("release_type", ("full", "canary"))
def test_listing_property_avm_production_cli_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    release_type: str,
) -> None:
    _production_env(monkeypatch)
    approval_path = tmp_path / f"{release_type}-approval.json"
    approval_path.write_text(
        json.dumps(
            _approval(
                model_name="listing_property_avm",
                model_version="2026.07.26.1",
                release_type=release_type,
            )
        ),
        encoding="utf-8",
    )
    application = BoundedModelTrainingRelease.__new__(
        BoundedModelTrainingRelease
    )
    resources = SimpleNamespace(
        application=application,
        close=lambda: None,
    )

    exit_code = release_main(
        [
            "promote",
            "--model",
            "listing_property_avm",
            "--version",
            "2026.07.26.1",
            "--approval-file",
            str(approval_path),
            "--rollback-target",
            "2026.07.25.1",
        ],
        resource_builder=lambda _settings: resources,
    )

    assert exit_code == 2
    failure = json.loads(capsys.readouterr().err)
    assert failure["status"] == "failed-closed"
    assert "production release is BLOCKED" in failure["message"]
    assert (
        "NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE"
        in failure["message"]
    )


_SITESCORE_BLOCK_REASON = (
    "SITESCORE_REAL_LABEL_EVIDENCE_AND_INDEPENDENT_APPROVAL_REQUIRED"
)


def _sitescore_dataset_rows() -> list[dict[str, object]]:
    snapshot_time = datetime(2026, 3, 29, 8, 0, tzinfo=UTC)
    prediction_time = datetime(2026, 3, 29, 9, 0, tzinfo=UTC)
    maturity_time = prediction_time + timedelta(days=90)
    as_of_time = maturity_time + timedelta(days=1)
    return [
        {
            "view_name": "candidate_site_view",
            "view_version": "candidate-site-view-v2",
            "entity_id": "site-001",
            "feature_snapshot_time": snapshot_time.isoformat(),
            "prediction_origin_time": prediction_time.isoformat(),
            "source_snapshot_ids": ["site-snap-0001"],
            "data_quality_score": 1.0,
            "confidence": 0.95,
            "labels": {"realized_90d_net_revenue": 525_000.0},
            "label_maturity_time": maturity_time.isoformat(),
            "training_as_of_time": as_of_time.isoformat(),
            "features": {
                "tenant_id": "tenant-modeling",
                "target_format_code": "flagship",
                "h3_index": "894ba06299fffff",
                "prior_90d_cell_net_revenue": 500_000.0,
            },
        },
        {
            "view_name": "candidate_site_view",
            "view_version": "candidate-site-view-v2",
            "entity_id": "site-002",
            "feature_snapshot_time": snapshot_time.isoformat(),
            "prediction_origin_time": prediction_time.isoformat(),
            "source_snapshot_ids": ["site-snap-0002"],
            "data_quality_score": 1.0,
            "confidence": 0.95,
            "labels": {"realized_90d_net_revenue": 480_000.0},
            "label_maturity_time": maturity_time.isoformat(),
            "training_as_of_time": as_of_time.isoformat(),
            "features": {
                "tenant_id": "tenant-modeling",
                "target_format_code": "express",
                "h3_index": "894ba06299fffff",
                "prior_90d_cell_net_revenue": 460_000.0,
            },
        },
    ]


def _register_promotable_sitescore_candidate(
    application: BoundedModelTrainingRelease,
    version: str,
    *,
    data_origin: str = "REAL",
    prepared: list[dict[str, Any]] | None = None,
) -> None:
    spec = MODEL_SPECS["sitescore"]
    service = application.service
    policy = model_performance_policy_for_model(spec.model_name)
    # ``prepared`` rows are recorded as ``train`` records them: ids over content.
    payload = snapshot_payload(prepared) if prepared else b""
    snapshot = service.register_dataset_snapshot(
        prepared or _sitescore_dataset_rows(),
        dataset_snapshot_id=(
            content_snapshot_id(payload)
            if prepared
            else f"{spec.model_name}-training-{version}"
        ),
    )
    thresholds = (
        MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
        MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
        MetricThreshold("normalized_mae", max_value=0.35),
    )
    metrics = {"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11}
    baseline_metrics = {
        "w4_smape": 0.15,
        "p80_coverage": 0.78,
        "normalized_mae": 0.15,
    }
    calibration_summary = {"p80_coverage": 0.82, "data_origin": data_origin}
    validation = service.validate_candidate(
        model_name=spec.model_name,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        thresholds=thresholds,
        segment_metrics=(
            SegmentMetric(
                segment_name="target_format_code",
                segment_value="flagship",
                metrics={"w4_smape": 0.10},
                record_count=1,
            ),
        ),
        calibration_summary=calibration_summary,
        decision_policy=policy,
    )
    assert validation.passed
    service.evaluate_backtest(
        model_name=spec.model_name,
        model_version=version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="abc1234",
        metrics=metrics,
        baseline_metrics=baseline_metrics,
        thresholds=thresholds,
        decision_policy=policy,
        calibration_summary=calibration_summary,
    )
    artifact = application.artifact_store.put_artifact(
        model_name=spec.model_name,
        version=version,
        kind="model",
        data=f"trained-sitescore-{version}".encode(),
        metadata={
            "dataset_snapshot_id": snapshot.dataset_snapshot_id,
            "data_origin": data_origin,
        },
    )
    candidate = model_version(
        version,
        snapshot.dataset_snapshot_id,
        model_name=spec.model_name,
    )._replace(
        artifact_uri=artifact.uri,
        feature_schema_version=spec.feature_schema_version,
        label_version=spec.label_version,
        monitoring_config={
            "artifact_sha256": artifact.content_digest,
            "data_origin": data_origin,
            **(
                {"dataset_snapshot_sha256": compute_content_digest(compress_snapshot(payload))}
                if prepared
                else {}
            ),
        },
    )
    service.register_model_version(
        model_version=candidate,
        model_card=model_card(
            version,
            snapshot.dataset_snapshot_id,
            validation.validation_run_id,
            model_name=spec.model_name,
        ),
        validation_run=validation,
    )


def _promotion_state_snapshot(
    application: BoundedModelTrainingRelease,
    transport: FakeGcsTransport,
    model_name: str,
    version: str,
) -> dict[str, Any]:
    repo = application.service.repository
    card = repo.get_model_card(model_name, version)
    return {
        "gcs_objects": {
            key: (bytes(data), dict(obj.metadata))
            for key, (data, obj) in transport.objects.items()
        },
        "release_revision": repo.get_release_revision(model_name),
        "sagas": list(repo.list_release_sagas(model_name)),
        "decisions": list(repo.list_release_decisions()),
        "aliases": {
            alias: repo.get_alias(model_name, alias)
            for alias in (
                ModelAlias.SHADOW,
                ModelAlias.CANARY,
                ModelAlias.PRODUCTION,
                ModelAlias.PREVIOUS_PRODUCTION,
            )
        },
        "model_version": repo.get_model_version(model_name, version),
        "model_card": card,
        "all_versions": list(repo.list_model_versions(model_name)),
        "audit_events": list(application.service.audit_log.list_events()),
    }


def test_sitescore_model_spec_blocks_production_release_without_affecting_other_models() -> None:
    sitescore = MODEL_SPECS["sitescore"]
    listing = MODEL_SPECS["listing_property_avm"]

    assert sitescore.production_release_enabled is False
    assert sitescore.production_block_reason == _SITESCORE_BLOCK_REASON
    assert listing.production_release_enabled is False
    assert (
        listing.production_block_reason
        == "NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE"
    )
    blocked = {
        key for key, spec in MODEL_SPECS.items() if not spec.production_release_enabled
    }
    assert blocked == {"listing_property_avm", "sitescore"}


@pytest.mark.parametrize(
    ("release_type", "role", "approver", "rollback_target"),
    (
        ("shadow", "model-review-board", "reviewer-17", None),
        ("shadow", "automated-validation-gate", "ml-training-operator", None),
        ("canary", "model-review-board", "reviewer-17", "2026.07.25.1"),
        ("full", "model-risk-owner", "risk-owner-1", "2026.07.25.1"),
    ),
)
def test_sitescore_promotion_blocks_all_release_types_with_zero_side_effects(
    release_type: str,
    role: str,
    approver: str,
    rollback_target: str | None,
) -> None:
    spec = MODEL_SPECS["sitescore"]
    transport = FakeGcsTransport()
    application = _promotion_application(transport=transport)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    if rollback_target is not None:
        _register_promotable_sitescore_candidate(application, rollback_target)
    version = "2026.07.26.1"
    _register_promotable_sitescore_candidate(application, version, data_origin="REAL")
    before = _promotion_state_snapshot(application, transport, spec.model_name, version)

    with pytest.raises(
        ModelTrainingConfigurationError,
        match=f"sitescore production release is BLOCKED: {_SITESCORE_BLOCK_REASON}",
    ):
        application.promote(
            spec=spec,
            version=version,
            approval_payload=_approval(
                model_name=spec.model_name,
                model_version=version,
                release_type=release_type,
                role=role,
                approver=approver,
            ),
            rollback_target=rollback_target,
        )

    assert _promotion_state_snapshot(application, transport, spec.model_name, version) == before


def test_sitescore_promotion_rejects_self_declared_real_and_incomplete_approvals_without_side_effects() -> None:
    spec = MODEL_SPECS["sitescore"]
    transport = FakeGcsTransport()
    application = _promotion_application(transport=transport)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    version = "2026.07.26.1"
    _register_promotable_sitescore_candidate(application, version, data_origin="REAL")
    before = _promotion_state_snapshot(application, transport, spec.model_name, version)

    cases: list[tuple[str, dict[str, object], str | None]] = [
        (
            version,
            {
                **_approval(
                    model_name=spec.model_name,
                    model_version=version,
                    release_type=release_type,
                ),
                "data_origin": "real",
                "label_origin": "real",
                "label_evidence_verified": True,
                "label_approver": "self-declared-owner",
            },
            None if release_type == "shadow" else "2026.07.25.1",
        )
        for release_type in ("shadow", "canary", "full")
    ]
    cases.extend(
        [
            (version, {}, None),
            (
                version,
                _approval(
                    model_name=spec.model_name,
                    model_version=version,
                    release_type="full",
                ),
                None,
            ),
            (
                "2026.07.99.1",
                _approval(
                    model_name=spec.model_name,
                    model_version="2026.07.99.1",
                    release_type="shadow",
                ),
                None,
            ),
        ]
    )

    for target_version, payload, rollback_target in cases:
        with pytest.raises(
            ModelTrainingConfigurationError,
            match=f"sitescore production release is BLOCKED: {_SITESCORE_BLOCK_REASON}",
        ):
            application.promote(
                spec=spec,
                version=target_version,
                approval_payload=payload,
                rollback_target=rollback_target,
            )

    assert _promotion_state_snapshot(application, transport, spec.model_name, version) == before


@pytest.mark.parametrize(
    ("case_id", "payload_builder", "rollback_target"),
    (
        (
            "shadow",
            lambda name, ver: _approval(
                model_name=name, model_version=ver, release_type="shadow"
            ),
            None,
        ),
        (
            "canary",
            lambda name, ver: _approval(
                model_name=name, model_version=ver, release_type="canary"
            ),
            "2026.07.25.1",
        ),
        (
            "full-self-declared-real",
            lambda name, ver: {
                **_approval(model_name=name, model_version=ver, release_type="full"),
                "data_origin": "real",
                "label_origin": "real",
            },
            "2026.07.25.1",
        ),
        (
            "incomplete",
            lambda name, _ver: {"model_name": name, "release_type": "full"},
            None,
        ),
    ),
)
def test_sitescore_promotion_cli_fails_closed_with_zero_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case_id: str,
    payload_builder: Callable[[str, str], dict[str, object]],
    rollback_target: str | None,
) -> None:
    spec = MODEL_SPECS["sitescore"]
    version = "2026.07.26.1"
    # Built first: the isolated registry must not pick up the remote URI below.
    transport = FakeGcsTransport()
    application = _promotion_application(transport=transport)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    if rollback_target is not None:
        _register_promotable_sitescore_candidate(application, rollback_target)
    _register_promotable_sitescore_candidate(application, version, data_origin="REAL")
    _production_env(monkeypatch)
    approval_path = tmp_path / f"sitescore-{case_id}-approval.json"
    approval_path.write_text(
        json.dumps(payload_builder(spec.model_name, version)),
        encoding="utf-8",
    )
    before = _promotion_state_snapshot(application, transport, spec.model_name, version)
    argv = [
        "promote",
        "--model",
        "sitescore",
        "--version",
        version,
        "--approval-file",
        str(approval_path),
    ]
    if rollback_target is not None:
        argv.extend(["--rollback-target", rollback_target])
    resources = SimpleNamespace(application=application, close=lambda: None)
    # Discard MLflow table-init logs emitted during fixture setup.
    capsys.readouterr()

    exit_code = release_main(argv, resource_builder=lambda _settings: resources)

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    failure = json.loads(captured.err)
    assert failure["status"] == "failed-closed"
    assert failure["error"] == "ModelTrainingConfigurationError"
    assert "sitescore production release is BLOCKED" in failure["message"]
    assert _SITESCORE_BLOCK_REASON in failure["message"]
    assert _promotion_state_snapshot(application, transport, spec.model_name, version) == before


def test_sitescore_promotion_cli_missing_approval_file_fails_closed_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = MODEL_SPECS["sitescore"]
    version = "2026.07.26.1"
    # Built first: the isolated registry must not pick up the remote URI below.
    transport = FakeGcsTransport()
    application = _promotion_application(transport=transport)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    _register_promotable_sitescore_candidate(application, version, data_origin="REAL")
    _production_env(monkeypatch)
    missing_approval = tmp_path / "does-not-exist.json"
    before = _promotion_state_snapshot(application, transport, spec.model_name, version)
    resources = SimpleNamespace(application=application, close=lambda: None)
    # Discard MLflow table-init logs emitted during fixture setup.
    capsys.readouterr()

    exit_code = release_main(
        [
            "promote",
            "--model",
            "sitescore",
            "--version",
            version,
            "--approval-file",
            str(missing_approval),
        ],
        resource_builder=lambda _settings: resources,
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    failure = json.loads(captured.err)
    assert failure["status"] == "failed-closed"
    assert _promotion_state_snapshot(application, transport, spec.model_name, version) == before


_LABEL_APPROVAL_GAP = "SITESCORE_LABEL_AUTHORITY_APPROVAL_MISSING"
_EXTERNAL_GAPS = {"MODEL_READY_SOURCE_UNKNOWN", _LABEL_APPROVAL_GAP}
_EVIDENCE_OBSERVED_AT = datetime(2026, 10, 17, tzinfo=UTC)
_EVIDENCE_VERSION = "2026.10.17.1"


def _prepared_sitescore_rows(count: int = 200) -> list[dict[str, Any]]:
    """Synthetic view rows, prepared by the code that prepares real training rows."""
    spec = MODEL_SPECS["sitescore"]
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows = []
    for index in range(count):
        opened = start + timedelta(days=index)
        rows.append(
            {
                "view_name": "candidate_site_view",
                "view_version": spec.expected_view_version,
                "entity_id": f"tenant-modeling:site-{index:04d}",
                "tenant_id": "tenant-modeling",
                "store_id": f"site-{index:04d}",
                "h3_index": "894ba06299fffff",
                "target_format_code": "flagship" if index % 2 else "express",
                "opened_on": opened.date(),
                "feature_snapshot_time": opened - timedelta(days=1),
                "prediction_origin_time": opened,
                "label_maturity_time": opened + timedelta(days=90),
                "source_snapshot_ids": [f"snap-{index:04d}", "\u5feb\u7167-shared"],
                "data_quality_score": 1.0,
                "confidence": 0.95,
                "is_training_eligible": True,
                "latitude": 25.033,
                "longitude": 121.565,
                "geocode_confidence": 0.95,
                "prior_90d_cell_net_revenue": 400_000.0 + index,
                "prior_90d_cell_transaction_count": 1000,
                "prior_90d_cell_store_count": 3,
                "realized_90d_net_revenue": 500_000.0 + index,
            }
        )
    loaded = LoadedModelReadyRows(
        rows=tuple(rows),
        relation=spec.relation,
        bounds=DataBounds(start, _EVIDENCE_OBSERVED_AT, 1000),
        query_sha256="c" * 64,
        as_of_time=_EVIDENCE_OBSERVED_AT,
    )
    return [dict(row.mapping) for row in prepare_model_rows(spec, loaded)]


def _matching_receipt(count: int = 200) -> dict[str, Any]:
    """A synthetic version 2 receipt that measured exactly the prepared rows."""
    ids = sorted({f"snap-{index:04d}" for index in range(count)} | {"\u5feb\u7167-shared"})
    idle = {
        "observed_count": None, "eligible_count": None, "total_row_count": None,
        "ineligible_row_count": None, "unknown_eligibility_row_count": None,
        "eligible_unlabeled_row_count": None, "quality_measured_row_count": None,
        "source_snapshot_count": None, "source_snapshot_sha256": None,
        "temporal_min": None, "temporal_max": None, "installer_sha256": None,
        "measurement_status": "NOT_QUERIED", "blocked_reason": "SYNTHETIC_NOT_QUERIED",
    }
    capabilities = {
        key: {
            **idle,
            "relation": MODEL_SPECS[key].relation,
            "view_version": MODEL_SPECS[key].expected_view_version,
            "expected_view_version": MODEL_SPECS[key].expected_view_version,
        }
        for key in model_ready_receipt.PRODUCTION_CAPABILITIES
    }
    capabilities["sitescore"].update(
        observed_count=count, eligible_count=count, total_row_count=count,
        ineligible_row_count=0, unknown_eligibility_row_count=0,
        eligible_unlabeled_row_count=0, quality_measured_row_count=count,
        source_snapshot_count=len(ids),
        source_snapshot_sha256=hashlib.sha256(
            ",".join(json.dumps(value, ensure_ascii=False) for value in ids).encode()
        ).hexdigest(),
        temporal_min="2026-01-01", temporal_max="2026-07-19",
        installer_sha256=hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest(),
        measurement_status="COMPLETE", blocked_reason=None,
    )
    return {
        "schema_version": 2, "kind": model_ready_receipt.RECEIPT_KIND,
        "inventory_version": "synthetic-label-gate", "observed_at": "2026-10-17T00:00:00Z",
        "observation": {
            "clock": "DATABASE", "isolation": "repeatable read", "snapshot": "10:10:",
        },
        "source_origin": "UNKNOWN", "row_scope": model_ready_receipt.ROW_SCOPE,
        "auto_seeded": False, "capabilities": capabilities,
    }


def _bind_receipt(
    monkeypatch: pytest.MonkeyPatch, path: Path, receipt: dict[str, Any] | None
) -> None:
    """Let the release rule read ``receipt`` through the real, verifying loader."""
    if receipt is not None:
        receipt.setdefault(
            "integrity", {"content_sha256": model_ready_receipt.compute_receipt_sha256(receipt)}
        )
        path.write_text(json.dumps(receipt), encoding="utf-8")
    load = model_ready_receipt.load_model_ready_receipt
    monkeypatch.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: load(path))


def _reported_gaps(message: str) -> set[str]:
    assert f"BLOCKED: {_SITESCORE_BLOCK_REASON};" in message
    gaps = message.partition("; evidence gaps: ")[2]
    listed, _, approval = gaps.partition(_LABEL_APPROVAL_GAP)
    assert approval.startswith(" (would have to bind receipt_sha256, installer_sha256, ")
    return {*filter(None, listed.split(", ")), _LABEL_APPROVAL_GAP}


def _refused_by_both_entries(
    application: BoundedModelTrainingRelease,
    transport: FakeGcsTransport,
    *,
    release_type: str = "shadow",
    rollback_target: str | None = None,
    claims: dict[str, object] | None = None,
) -> set[str]:
    """Both release entries refuse for the same gaps and change nothing."""
    spec = MODEL_SPECS["sitescore"]
    assert spec.production_release_enabled is False
    service = application.service
    state = lambda: _promotion_state_snapshot(  # noqa: E731
        application, transport, spec.model_name, _EVIDENCE_VERSION
    )
    before = state()
    with pytest.raises(ModelTrainingConfigurationError) as promoted:
        application.promote(
            spec=spec,
            version=_EVIDENCE_VERSION,
            approval_payload={
                **_approval(
                    model_name=spec.model_name,
                    model_version=_EVIDENCE_VERSION,
                    release_type=release_type,
                ),
                **(claims or {}),
            },
            rollback_target=rollback_target,
        )
    assert state() == before
    with pytest.raises(LearningHubError) as requested:
        service.request_release(
            model_name=spec.model_name,
            version=_EVIDENCE_VERSION,
            release_type=ReleaseType[release_type.upper()],
            reason="synthetic refusal",
            approval_id="MRB-synthetic",
            rollback_target=rollback_target,
            monitoring_window="48h",
            success_criteria=("alias resolves",),
            fail_criteria=("inference fails",),
            requested_by="ml-training-operator",
            approved_by="reviewer-a",
            expected_release_revision=0,
            idempotency_key="synthetic-refusal",
        )
    assert state() == before
    assert all(alias is None for alias in before["aliases"].values()) or rollback_target
    assert str(promoted.value) == str(requested.value)
    return _reported_gaps(str(promoted.value))


def _sitescore(receipt: dict[str, Any], **changes: Any) -> None:
    receipt["capabilities"]["sitescore"].update(changes)


def _each(**changes: Any) -> Callable[[list[dict[str, Any]]], None]:
    return lambda rows: [row.update(changes) for row in rows]


def _partial(field: str) -> Callable[[dict[str, Any]], None]:
    return lambda receipt: _sitescore(
        receipt, **{field: None, "measurement_status": "PARTIAL"}
    )


def _historical(receipt: dict[str, Any]) -> None:
    receipt.clear()
    receipt.update(
        json.loads(model_ready_receipt.RECEIPT_PATH.read_text(encoding="utf-8"))
    )
    assert receipt["schema_version"] == 1


def _not_queried(receipt: dict[str, Any]) -> None:
    queried = receipt["capabilities"]["sitescore"]
    idle = receipt["capabilities"]["avm"]
    queried.update({key: idle[key] for key in idle if key not in (
        "relation", "view_version", "expected_view_version")})


_RECEIPT_COUNTEREXAMPLES: dict[str, tuple[Callable[[dict[str, Any]], None], set[str]]] = {
    "v1": (_historical, {"MODEL_READY_RECEIPT_NOT_V2"}),
    "edited-after-hashing": (
        lambda r: r.update(integrity={"content_sha256": "0" * 64}),
        {"MODEL_READY_RECEIPT_UNVERIFIED"},
    ),
    "claims-verified-origin": (
        lambda r: r.update(source_origin="REAL"), {"MODEL_READY_RECEIPT_UNVERIFIED"},
    ),
    "simulated-origin": (
        lambda r: r.update(source_origin="SIMULATED"),
        {"MODEL_READY_SOURCE_SIMULATED", "CANDIDATE_DATA_ORIGIN_MISMATCH"},
    ),
    "caller-clock": (
        lambda r: r.update(
            observation={"clock": "CALLER", "isolation": None, "snapshot": None}
        ),
        {"MODEL_READY_OBSERVATION_UNBOUND"},
    ),
    "not-queried": (
        _not_queried,
        {
            "MODEL_READY_MEASUREMENT_NOT_QUERIED", "RECEIPT_INSTALLER_SHA256_MISSING",
            "RECEIPT_SOURCE_SNAPSHOT_SHA256_MISSING", "RECEIPT_TEMPORAL_MIN_MISSING",
            "RECEIPT_TEMPORAL_MAX_MISSING", "RECEIPT_OBSERVED_COUNT_MISSING",
            "RECEIPT_QUALITY_MEASURED_ROW_COUNT_MISSING",
        },
    ),
    "other-relation": (
        lambda r: _sitescore(r, relation="model_ready.other_view"),
        {"RECEIPT_RELATION_MISMATCH"},
    ),
    "other-view-version": (
        lambda r: _sitescore(
            r, view_version="candidate-site-view-v1",
            expected_view_version="candidate-site-view-v1",
        ),
        {"RECEIPT_VIEW_VERSION_MISMATCH"},
    ),
    "installer-missing": (
        _partial("installer_sha256"),
        {"MODEL_READY_MEASUREMENT_PARTIAL", "RECEIPT_INSTALLER_SHA256_MISSING"},
    ),
    "installer-other": (
        lambda r: _sitescore(r, installer_sha256="d" * 64),
        {"RECEIPT_INSTALLER_SHA256_MISMATCH"},
    ),
    "observed-later": (
        lambda r: r.update(observed_at="2026-10-18T00:00:00Z"),
        {"CANDIDATE_TRAINING_CUTOFF_MISMATCH"},
    ),
    "observed-before-maturity": (
        lambda r: r.update(observed_at="2026-10-16T00:00:00Z"),
        {"CANDIDATE_TRAINING_CUTOFF_MISMATCH", "CANDIDATE_LABEL_MATURITY_AFTER_RECEIPT"},
    ),
    "other-source-snapshots": (
        lambda r: _sitescore(r, source_snapshot_sha256="e" * 64),
        {"CANDIDATE_SOURCE_SNAPSHOT_SHA256_MISMATCH"},
    ),
    "wider-view-than-training": (
        lambda r: _sitescore(
            r, observed_count=201, eligible_count=201, total_row_count=201,
            quality_measured_row_count=201,
        ),
        {"CANDIDATE_ROW_SCOPE_MISMATCH"},
    ),
    "other-period": (
        lambda r: _sitescore(r, temporal_min="2025-12-31"),
        {"CANDIDATE_DATA_PERIOD_MISMATCH"},
    ),
    "quality-below-minimum": (
        lambda r: _sitescore(r, quality_measured_row_count=199),
        {"RECEIPT_QUALITY_MEASURED_ROW_COUNT_BELOW_MINIMUM"},
    ),
}

# Every change is made before the snapshot id and digest are computed, so each
# candidate is consistent with itself and differs from the receipt in one fact.
_ROW_COUNTEREXAMPLES: dict[str, tuple[Callable[[list[dict[str, Any]]], None], set[str]]] = {
    "below-200-rows-of-the-view": (
        lambda rows: rows.pop(100),
        {"CANDIDATE_ROW_SCOPE_MISMATCH", "CANDIDATE_SOURCE_SNAPSHOT_SHA256_MISMATCH"},
    ),
    "later-cutoff": (
        _each(training_as_of_time=_EVIDENCE_OBSERVED_AT + timedelta(microseconds=1)),
        {"CANDIDATE_TRAINING_CUTOFF_MISMATCH"},
    ),
    "other-source": (
        lambda rows: rows[0].update(
            source_snapshot_ids=[
                "other" if item == "snap-0000" else item
                for item in rows[0]["source_snapshot_ids"]
            ]
        ),
        {"CANDIDATE_SOURCE_SNAPSHOT_SHA256_MISMATCH"},
    ),
    "no-query-lineage": (
        lambda rows: [
            row.update(
                source_snapshot_ids=[
                    item for item in row["source_snapshot_ids"] if not item.startswith("postgres:")
                ]
            )
            for row in rows
        ],
        {"CANDIDATE_QUERY_LINEAGE_MISSING"},
    ),
    "two-queries": (
        lambda rows: rows[0]["source_snapshot_ids"].append(
            f"postgres:model_ready.candidate_site_view:sha256:{'f' * 64}"
        ),
        {"CANDIDATE_QUERY_LINEAGE_MISSING"},
    ),
    "unknown-opening-day": (
        lambda rows: rows[5].update(entity_id="site-without-day"),
        {"CANDIDATE_DATA_PERIOD_MISSING"},
    ),
    "repeated-row": (
        lambda rows: rows[5].update(entity_id=rows[4]["entity_id"]),
        {"CANDIDATE_ROWS_DUPLICATED"},
    ),
}


def _change_version(**changes: Any) -> Callable[[Any, Any], None]:
    def change(repository: Any, candidate: Any) -> None:
        repository.save_model_version(candidate._replace(**changes))

    return change


def _change_config(**changes: Any) -> Callable[[Any, Any], None]:
    def change(repository: Any, candidate: Any) -> None:
        config = {**candidate.monitoring_config, **changes}
        repository.save_model_version(
            candidate._replace(
                monitoring_config={k: v for k, v in config.items() if v is not None}
            )
        )

    return change


def _change_records(**changes: Any) -> Callable[[Any, Any], None]:
    def change(repository: Any, candidate: Any) -> None:
        snapshot = repository.get_dataset_snapshot(candidate.dataset_snapshot_id)
        first = replace(snapshot.records[0], **changes)
        repository.save_dataset_snapshot(
            replace(snapshot, records=(first, *snapshot.records[1:]))
        )

    return change


def _drop_snapshot(repository: Any, candidate: Any) -> None:
    snapshot = repository.get_dataset_snapshot(candidate.dataset_snapshot_id)
    repository.save_dataset_snapshot(replace(snapshot, records=()))


_CONTENT_CHANGED = {
    "CANDIDATE_DATASET_SNAPSHOT_CONTENT_MISMATCH", "CANDIDATE_DATASET_SNAPSHOT_SHA256_MISMATCH",
}
_CANDIDATE_COUNTEREXAMPLES: dict[str, tuple[Callable[[Any, Any], None], set[str]]] = {
    "snapshot-digest-missing": (
        _change_config(dataset_snapshot_sha256=None), {"CANDIDATE_DATASET_SNAPSHOT_SHA256_MISSING"},
    ),
    "snapshot-digest-other": (
        _change_config(dataset_snapshot_sha256="sha256:" + "0" * 64),
        {"CANDIDATE_DATASET_SNAPSHOT_SHA256_MISMATCH"},
    ),
    "label-value-edited-later": (
        _change_records(labels={"realized_90d_net_revenue": 9.0}), _CONTENT_CHANGED,
    ),
    "cutoff-missing": (
        _change_records(training_as_of_time=None),
        {*_CONTENT_CHANGED, "CANDIDATE_TRAINING_CUTOFF_MISSING"},
    ),
    "maturity-missing": (
        _change_records(label_maturity_time=None),
        {*_CONTENT_CHANGED, "CANDIDATE_LABEL_MATURITY_MISSING"},
    ),
    # Registration already refuses these two, so only a later edit can cause them.
    "other-view-version": (
        _change_records(view_version="candidate-site-view-v1"),
        {*_CONTENT_CHANGED, "CANDIDATE_VIEW_VERSION_MISMATCH"},
    ),
    "label-missing": (
        _change_records(labels={}), {*_CONTENT_CHANGED, "CANDIDATE_LABEL_MISSING"},
    ),
    "other-feature-schema": (
        _change_version(feature_schema_version="candidate-site-view-v1"),
        {"CANDIDATE_FEATURE_SCHEMA_VERSION_MISMATCH"},
    ),
    "other-label-version": (
        _change_version(label_version="sitescore-realized-90d-net-revenue-v0"),
        {"CANDIDATE_LABEL_VERSION_MISMATCH"},
    ),
    "snapshot-missing": (_drop_snapshot, {"CANDIDATE_DATASET_SNAPSHOT_MISSING"}),
    "origin-missing": (
        _change_config(data_origin=None),
        {"CANDIDATE_DATA_ORIGIN_MISSING", "CANDIDATE_BACKTEST_DATA_ORIGIN_MISMATCH"},
    ),
    "origin-differs-from-backtest": (
        _change_config(data_origin="SIMULATED"),
        {"CANDIDATE_DATA_ORIGIN_SIMULATED_DEV_ONLY", "CANDIDATE_BACKTEST_DATA_ORIGIN_MISMATCH"},
    ),
}


def _evidence_application(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    receipt: dict[str, Any] | None,
    rows: list[dict[str, Any]] | None = None,
    data_origin: str = "REAL",
) -> tuple[BoundedModelTrainingRelease, FakeGcsTransport]:
    transport = FakeGcsTransport()
    application = _promotion_application(transport=transport)
    enable_model_publish(application.service, tenant_id="tenant-modeling")
    _register_promotable_sitescore_candidate(
        application, _EVIDENCE_VERSION, data_origin=data_origin,
        prepared=rows or _prepared_sitescore_rows(),
    )
    _bind_receipt(monkeypatch, tmp_path / "receipt.json", receipt)
    return application, transport


@pytest.mark.parametrize(
    "claims",
    (
        {},
        {
            "data_origin": "real", "label_origin": "real", "real": True,
            "label_evidence_verified": True, "label_approver": "self-declared-owner",
            "receipt_sha256": "0" * 64,
        },
    ),
    ids=("model-approval-only", "self-declared-real"),
)
def test_sitescore_matching_evidence_still_lacks_origin_and_label_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, claims: dict[str, object]
) -> None:
    """Every verifiable binding matches; only the two external facts are left."""
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt()
    )
    assert _refused_by_both_entries(application, transport, claims=claims) == _EXTERNAL_GAPS

    # Turning the disable flag off does not release anything through promote.
    spec = replace(MODEL_SPECS["sitescore"], production_release_enabled=True)
    before = _promotion_state_snapshot(
        application, transport, spec.model_name, _EVIDENCE_VERSION
    )
    with pytest.raises(ModelTrainingConfigurationError, match=_LABEL_APPROVAL_GAP):
        application.promote(
            spec=spec,
            version=_EVIDENCE_VERSION,
            approval_payload={
                **_approval(model_name=spec.model_name, model_version=_EVIDENCE_VERSION),
                **claims,
            },
            rollback_target=None,
        )
    assert before == _promotion_state_snapshot(
        application, transport, spec.model_name, _EVIDENCE_VERSION
    )


@pytest.mark.parametrize("case", _RECEIPT_COUNTEREXAMPLES)
def test_sitescore_receipt_counterexamples_name_the_exact_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    change, expected = _RECEIPT_COUNTEREXAMPLES[case]
    receipt = _matching_receipt()
    change(receipt)
    application, transport = _evidence_application(monkeypatch, tmp_path, receipt=receipt)
    gaps = _refused_by_both_entries(application, transport)
    unread = {"MODEL_READY_RECEIPT_NOT_V2", "MODEL_READY_RECEIPT_UNVERIFIED"}
    # A receipt that cannot be read as version 2 states no origin either.
    if expected & unread or "MODEL_READY_SOURCE_SIMULATED" in expected:
        assert gaps == {*expected, _LABEL_APPROVAL_GAP}
    else:
        assert gaps == expected | _EXTERNAL_GAPS


def test_sitescore_missing_receipt_is_a_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    application, transport = _evidence_application(monkeypatch, tmp_path, receipt=None)
    assert _refused_by_both_entries(application, transport) == {
        "MODEL_READY_RECEIPT_UNVERIFIED", _LABEL_APPROVAL_GAP,
    }


@pytest.mark.parametrize("case", _ROW_COUNTEREXAMPLES)
def test_sitescore_training_row_counterexamples_name_the_exact_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    change, expected = _ROW_COUNTEREXAMPLES[case]
    rows = _prepared_sitescore_rows()
    change(rows)
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt(), rows=rows
    )
    assert _refused_by_both_entries(application, transport) == expected | _EXTERNAL_GAPS


@pytest.mark.parametrize("case", _CANDIDATE_COUNTEREXAMPLES)
def test_sitescore_candidate_counterexamples_name_the_exact_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    change, expected = _CANDIDATE_COUNTEREXAMPLES[case]
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt()
    )
    repository = application.service.repository
    name = MODEL_SPECS["sitescore"].model_name
    change(repository, repository.get_model_version(name, _EVIDENCE_VERSION))
    assert _refused_by_both_entries(application, transport) == expected | _EXTERNAL_GAPS


def test_sitescore_promote_compares_the_candidate_with_its_card_and_backtest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """LearningHub refuses these earlier, in its own validation binding check."""
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt()
    )
    spec, repository = MODEL_SPECS["sitescore"], application.service.repository
    candidate = repository.get_model_version(spec.model_name, _EVIDENCE_VERSION)
    other = _prepared_sitescore_rows()
    other[0]["labels"] = {spec.label_name: 1.0}
    payload = snapshot_payload(other)
    snapshot = application.service.register_dataset_snapshot(
        other, dataset_snapshot_id=content_snapshot_id(payload)
    )
    repository.save_model_version(
        candidate._replace(
            dataset_snapshot_id=snapshot.dataset_snapshot_id,
            monitoring_config={
                **candidate.monitoring_config,
                "dataset_snapshot_sha256": compute_content_digest(compress_snapshot(payload)),
            },
        )
    )
    for version, expected in (
        (
            _EVIDENCE_VERSION,
            {
                "CANDIDATE_CARD_DATASET_SNAPSHOT_MISMATCH",
                "CANDIDATE_BACKTEST_DATASET_SNAPSHOT_MISMATCH",
            },
        ),
        ("2026.10.99.1", {"CANDIDATE_NOT_REGISTERED"}),
    ):
        before = _promotion_state_snapshot(application, transport, spec.model_name, version)
        with pytest.raises(ModelTrainingConfigurationError) as refused:
            application.promote(
                spec=spec,
                version=version,
                approval_payload=_approval(model_name=spec.model_name, model_version=version),
                rollback_target=None,
            )
        assert _reported_gaps(str(refused.value)) == expected | _EXTERNAL_GAPS
        assert before == _promotion_state_snapshot(
            application, transport, spec.model_name, version
        )


@pytest.mark.parametrize(
    ("origin", "expected"),
    (
        ("UNKNOWN", {"MODEL_READY_SOURCE_UNKNOWN"}),
        ("SIMULATED", {"MODEL_READY_SOURCE_SIMULATED"}),
    ),
)
def test_sitescore_simulated_candidate_stays_dev_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, origin: str, expected: set[str]
) -> None:
    receipt = _matching_receipt()
    receipt["source_origin"] = origin
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=receipt, data_origin="SIMULATED"
    )
    assert _refused_by_both_entries(application, transport) == {
        *expected, "CANDIDATE_DATA_ORIGIN_SIMULATED_DEV_ONLY", _LABEL_APPROVAL_GAP,
    }


@pytest.mark.parametrize("release_type", ("canary", "full"))
def test_sitescore_rollback_target_must_be_another_approved_production(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, release_type: str
) -> None:
    """The first version has nothing to return to, and cannot name itself."""
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt()
    )
    repository = application.service.repository
    name, previous = MODEL_SPECS["sitescore"].model_name, "2026.10.16.1"

    def gaps(target: str) -> set[str]:
        reported = _refused_by_both_entries(
            application, transport, release_type=release_type, rollback_target=target
        )
        assert reported >= _EXTERNAL_GAPS
        return reported - _EXTERNAL_GAPS

    assert gaps(_EVIDENCE_VERSION) == {"ROLLBACK_TARGET_IS_THE_RELEASED_VERSION"}
    assert gaps(previous) == {"ROLLBACK_TARGET_MISSING"}
    _register_promotable_sitescore_candidate(application, previous)
    assert gaps(previous) == {"ROLLBACK_TARGET_MISSING"}
    # Synthetic history: FULL moves this version to PREVIOUS_PRODUCTION.
    repository.set_alias(name, ModelAlias.PRODUCTION, previous)
    assert gaps(previous) == set()
    assert gaps("2026.10.15.1") == {"ROLLBACK_TARGET_NOT_PREVIOUS_PRODUCTION"}
    card = repository.get_model_card(name, previous)
    repository.save_model_card(replace(card, approvals=()))
    assert gaps(previous) == {"ROLLBACK_TARGET_NOT_APPROVED"}


def test_sitescore_promoted_rollback_names_the_previous_production(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    application, transport = _evidence_application(
        monkeypatch, tmp_path, receipt=_matching_receipt()
    )
    spec, previous = MODEL_SPECS["sitescore"], "2026.10.16.1"
    _register_promotable_sitescore_candidate(application, previous)
    repository = application.service.repository
    repository.set_alias(spec.model_name, ModelAlias.PRODUCTION, _EVIDENCE_VERSION)

    def gaps(target: str | None) -> set[str]:
        before = _promotion_state_snapshot(
            application, transport, spec.model_name, _EVIDENCE_VERSION
        )
        with pytest.raises(ModelTrainingConfigurationError) as refused:
            application.promote(
                spec=spec,
                version=_EVIDENCE_VERSION,
                approval_payload=_approval(
                    model_name=spec.model_name,
                    model_version=_EVIDENCE_VERSION,
                    release_type="rollback",
                ),
                rollback_target=target,
            )
        assert before == _promotion_state_snapshot(
            application, transport, spec.model_name, _EVIDENCE_VERSION
        )
        return _reported_gaps(str(refused.value)) - _EXTERNAL_GAPS

    assert gaps(None) == gaps(previous) == {"ROLLBACK_TARGET_MISSING"}
    repository.set_alias(spec.model_name, ModelAlias.PREVIOUS_PRODUCTION, _EVIDENCE_VERSION)
    assert gaps(None) == gaps(_EVIDENCE_VERSION) == {"ROLLBACK_TARGET_IS_THE_RELEASED_VERSION"}
    repository.set_alias(spec.model_name, ModelAlias.PREVIOUS_PRODUCTION, previous)
    assert gaps(None) == gaps(previous) == set()


def test_documented_package_contains_no_embedded_credentials() -> None:
    paths = (
        Path("infra/mlflow/Dockerfile"),
        Path("infra/mlflow/README.md"),
        Path("product_ops/modeling/README.md"),
    )
    combined = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    assert "BEGIN PRIVATE KEY" not in combined
    assert "GOOGLE_APPLICATION_CREDENTIALS=" not in combined
    assert "postgresql://admin:password@" not in combined
    assert "service_account" not in combined.lower()
    approval_example = json.loads(
        """
        {
          "approval_id": "MRB-1",
          "decision": "approved"
        }
        """
    )
    assert "token" not in approval_example


def test_mlflow_image_installs_its_postgresql_runtime_driver() -> None:
    requirements = Path("infra/mlflow/requirements.txt").read_text(encoding="utf-8")
    dockerfile = Path("infra/mlflow/Dockerfile").read_text(encoding="utf-8")
    assert "psycopg2-binary==2.9.10" in requirements
    assert 'python -c "import mlflow, psycopg2"' in dockerfile


def np_is_finite(value: float) -> bool:
    return value == value and value not in {float("inf"), float("-inf")}
