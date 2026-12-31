"""Model-ready dataset-snapshot materialization (ODP-GAP-VIEWS-001).

These tests prove that live model-ready view rows are materialized into a
durable, point-in-time correct dataset snapshot with an auditable lineage and
quality header, a reproducible id, and fail-closed behaviour when the upstream
live inputs are absent.

"Process restart" is simulated by closing the durable engine and rebuilding the
durable repositories/recorder against the same on-disk SQLite file.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import threading
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest

from apps.data_platform.serialization import aggregate_checksum
from models.model_ready.contracts import (
    MODEL_SPECS,
    DataBounds,
    ModelTrainingConfigurationError,
)
from models.model_ready.storage import ModelReadyDataError, PostgresModelReadySource
from modules.learninghub.domain import DatasetQualityAdmissionError, PointInTimeViolation
from modules.learninghub.domain.dataset_snapshot import model_ready_record_from_mapping
from modules.learninghub.infrastructure import InMemoryLearningHubRepository
from product_ops.modeling.forecast_training import expand_forecast_horizon_rows
from product_ops.modeling.install_views import MODEL_READY_SQL_PATH, ModelReadyViewInstaller
from product_ops.modeling.release import _content_snapshot_id, _snapshot_payload, prepare_model_rows
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.model_ready import (
    DatasetSnapshotMaterializer,
    DocumentStoreLineageRecorder,
    InMemoryLineageRecorder,
    LineageConflictError,
    MissingLiveInputError,
    build_lineage_manifest,
)
from shared.infrastructure.persistence.repositories import DurableLearningHubRepository

FEATURE_TIME = datetime(2026, 6, 27, tzinfo=UTC)


def _row(
    entity_id: str,
    *,
    quality: float = 1.0,
    confidence: float = 1.0,
    training: bool = True,
    **extra: object,
) -> dict:
    row = {
        "view_name": "forecast_training_view",
        "view_version": "v1",
        "entity_id": entity_id,
        "feature_snapshot_time": "2026-06-27T00:00:00Z",
        "prediction_origin_time": "2026-06-27T00:00:00Z",
        "source_snapshot_ids": ["txn-20260626", "machine-20260626"],
        "data_quality_score": quality,
        "confidence": confidence,
        "is_training_eligible": training,
    }
    row.update(extra)
    return row


def _durable_materializer(db_path) -> tuple[DatasetSnapshotMaterializer, SqliteEngine]:
    engine = SqliteEngine(db_path)
    store = SqliteDocumentStore(engine)
    materializer = DatasetSnapshotMaterializer(
        DurableLearningHubRepository(store),
        DocumentStoreLineageRecorder(store),
    )
    return materializer, engine


def test_materialize_persists_snapshot_with_reproducible_id_and_lineage(tmp_path) -> None:
    materializer, engine = _durable_materializer(tmp_path / "durable.sqlite3")
    try:
        result = materializer.materialize(
            [_row("store-1", quality=0.9), _row("store-2", training=False, quality=0.8)],
            run_id="run-forecast-20260627",
        )
    finally:
        engine.close()

    snapshot = result.snapshot
    manifest = result.lineage

    # Reproducible, content-addressed id (no id was supplied).
    assert snapshot.dataset_snapshot_id.startswith("ds_")
    # Lineage indexes provenance, view versions, and the eligibility splits.
    assert manifest.source_snapshot_ids == ("machine-20260626", "txn-20260626")
    assert manifest.view_versions == {"forecast_training_view": "v1"}
    assert manifest.entity_count == 2
    assert manifest.row_count == 2
    assert manifest.training_record_count == 1
    assert manifest.scoring_record_count == 2
    # Quality flags: mean and worst-case are both surfaced.
    assert manifest.quality_score == pytest.approx(0.85)
    assert manifest.min_quality_score == pytest.approx(0.8)
    # The manifest can be projected onto the canonical snapshot registry row.
    audit_row = manifest.to_audit_snapshot_row()
    assert audit_row["snapshot_type"] == "model_ready"
    assert audit_row["row_count"] == 2
    assert audit_row["created_by_run_id"] == "run-forecast-20260627"
    assert audit_row["quality_score"] == pytest.approx(0.85)
    assert audit_row["quality_score_status"] == "measured"


def test_materialized_snapshot_survives_process_restart(tmp_path) -> None:
    db_path = tmp_path / "durable.sqlite3"
    writer, engine = _durable_materializer(db_path)
    try:
        result = writer.materialize([_row("store-1")], run_id="run-1")
        snapshot_id = result.snapshot.dataset_snapshot_id
    finally:
        engine.close()

    # Rebuild against the same file -> the snapshot and its lineage are both back.
    reader, engine2 = _durable_materializer(db_path)
    try:
        reloaded = reader.get(snapshot_id)
    finally:
        engine2.close()

    assert reloaded is not None
    assert reloaded.snapshot.dataset_snapshot_id == snapshot_id
    assert reloaded.lineage.run_id == "run-1"
    assert reloaded.lineage.source_snapshot_ids == ("machine-20260626", "txn-20260626")


def test_materialize_fails_closed_on_absent_live_inputs() -> None:
    repository = InMemoryLearningHubRepository()
    materializer = DatasetSnapshotMaterializer(repository)

    with pytest.raises(MissingLiveInputError):
        materializer.materialize([], run_id="run-empty")

    # A zero-arg reader that yields nothing is treated identically (fail-closed).
    with pytest.raises(MissingLiveInputError):
        materializer.materialize(lambda: iter(()), run_id="run-empty")


def test_point_in_time_violation_blocks_materialization_without_persisting() -> None:
    recorder = InMemoryLineageRecorder()
    materializer = DatasetSnapshotMaterializer(InMemoryLearningHubRepository(), recorder)

    with pytest.raises(PointInTimeViolation):
        materializer.materialize(
            [
                _row(
                    "store-1",
                    labels={"daily_net_revenue": 1800.0},
                    label_maturity_time="2026-06-28T00:00:00Z",
                )
            ],
            run_id="run-leaky",
        )

    # Fail-closed: nothing was written for the rejected dataset.
    assert recorder.list_all() == []


def test_rematerialization_is_reproducible_and_idempotent() -> None:
    recorder = InMemoryLineageRecorder()
    materializer = DatasetSnapshotMaterializer(InMemoryLearningHubRepository(), recorder)

    first = materializer.materialize([_row("store-1"), _row("store-2")], run_id="run-a")
    second = materializer.materialize([_row("store-2"), _row("store-1")], run_id="run-b")

    # Same rows (order-independent) -> same content-addressed id, single stored row.
    assert first.snapshot.dataset_snapshot_id == second.snapshot.dataset_snapshot_id
    assert len(recorder.list_all()) == 1


def test_conflicting_lineage_under_pinned_id_is_rejected() -> None:
    repository = InMemoryLearningHubRepository()
    materializer = DatasetSnapshotMaterializer(repository)

    materializer.materialize([_row("store-1")], run_id="run-a", dataset_snapshot_id="ds-pinned")

    with pytest.raises(LineageConflictError):
        materializer.materialize(
            [_row("store-1", source_snapshot_ids=["txn-DIFFERENT"])],
            run_id="run-b",
            dataset_snapshot_id="ds-pinned",
        )


def test_build_lineage_manifest_counts_excluded_records() -> None:
    materializer = DatasetSnapshotMaterializer(InMemoryLearningHubRepository())
    result = materializer.materialize(
        [
            _row("store-1"),
            _row("store-2", training=False, exclusion_reason="label_not_mature"),
        ],
        run_id="run-x",
    )

    assert result.lineage.excluded_record_count == 1
    # Deterministic given the snapshot; recomputed manifest matches the stored one.
    recomputed = build_lineage_manifest(
        result.snapshot,
        run_id="run-x",
        materialized_at=result.lineage.materialized_at,
    )
    assert recomputed == result.lineage


def test_to_audit_snapshot_row_quality_score_status_mapping() -> None:
    materializer = DatasetSnapshotMaterializer(InMemoryLearningHubRepository())
    result = materializer.materialize([_row("store-1", quality=0.95)], run_id="run-measured")
    measured_row = result.lineage.to_audit_snapshot_row()
    assert measured_row["quality_score"] == 0.95
    assert measured_row["quality_score_status"] == "measured"

    # When quality score is absent/None on manifest
    manifest = result.lineage
    manifest_unmeasured = build_lineage_manifest(
        result.snapshot,
        run_id="run-unmeasured",
        materialized_at=manifest.materialized_at,
    )
    object.__setattr__(manifest_unmeasured, "quality_score", None)
    unmeasured_row = manifest_unmeasured.to_audit_snapshot_row()
    assert unmeasured_row["quality_score"] is None
    assert unmeasured_row["quality_score_status"] == "unmeasured"


_PG_NAMESPACE = UUID("31b0e14e-31a8-4f41-a217-758d7b64a6c9")
_READBACK_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py"
)


@lru_cache(maxsize=1)
def _load_readback():
    spec = importlib.util.spec_from_file_location("odp_sim_readback_mat", _READBACK_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _uuid(label: str) -> UUID:
    return uuid5(_PG_NAMESPACE, label)


def _utc_at(day: date, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


class _PsycopgClient:
    def __init__(
        self,
        connection: Any,
        *,
        verification_connection_factory: Any = None,
    ) -> None:
        self.connection = connection
        self._verification_connection_factory = verification_connection_factory

    @contextmanager
    def transaction(self):
        with self.connection.transaction():
            yield self

    @contextmanager
    def open_readonly_verification_client(self, *, timeout_ms: int):
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        if self._verification_connection_factory is None:
            raise RuntimeError("readonly verification connection source is not configured")
        conn = self._verification_connection_factory(timeout_ms)
        try:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
            yield _PsycopgClient(conn)
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            conn.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.connection.execute(sql.replace("?", "%s"), params)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql.replace("?", "%s"), params)
        names = [col.name for col in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


def _install_forecast_canonical_schema(connection: Any) -> None:
    connection.execute(
        """
        CREATE SCHEMA core;
        CREATE SCHEMA data_plane;

        CREATE TABLE core.address_locations (
            address_id UUID PRIMARY KEY,
            city TEXT,
            district TEXT,
            latitude NUMERIC,
            longitude NUMERIC,
            geocode_confidence NUMERIC,
            h3_res_9 TEXT
        );

        CREATE TABLE core.stores (
            store_id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL,
            store_status TEXT NOT NULL DEFAULT 'open',
            store_format_code TEXT,
            opened_on DATE,
            address_id UUID,
            source_store_id TEXT,
            effective_from TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01 00:00:00Z',
            effective_to TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31 23:59:59Z',
            is_current BOOLEAN NOT NULL DEFAULT TRUE,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01 00:00:00Z'
        );

        CREATE TABLE core.machines (
            machine_id UUID PRIMARY KEY,
            store_id UUID NOT NULL,
            source_machine_id TEXT,
            machine_status TEXT NOT NULL DEFAULT 'active',
            effective_from TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01 00:00:00Z',
            effective_to TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31 23:59:59Z',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01 00:00:00Z'
        );

        CREATE TABLE core.transactions (
            transaction_id UUID PRIMARY KEY,
            store_id UUID NOT NULL,
            event_time TIMESTAMPTZ NOT NULL,
            observation_time TIMESTAMPTZ NOT NULL,
            ingested_at TIMESTAMPTZ NOT NULL,
            net_amount NUMERIC NOT NULL,
            currency TEXT NOT NULL,
            transaction_status TEXT NOT NULL
        );

        CREATE TABLE data_plane.ingestion_runs (
            run_id UUID PRIMARY KEY,
            source_database TEXT NOT NULL DEFAULT 'fongniao_prod',
            source_kind TEXT NOT NULL,
            partition_key TEXT NOT NULL,
            status TEXT NOT NULL,
            processed_count BIGINT NOT NULL,
            valid_loaded BIGINT NOT NULL,
            quarantined_count BIGINT NOT NULL,
            reconciled BOOLEAN NOT NULL,
            partition_complete BOOLEAN NOT NULL,
            resumed_from TEXT,
            final_cursor TEXT,
            source_checksum TEXT,
            raw_checksum TEXT,
            canonical_checksum TEXT,
            window_start TIMESTAMPTZ,
            window_end TIMESTAMPTZ,
            started_at TIMESTAMPTZ NOT NULL,
            finished_at TIMESTAMPTZ,
            reference_snapshot_ids UUID[],
            reference_snapshot_finished_at TIMESTAMPTZ
        );

        CREATE TABLE data_plane.canonical_lineage (
            source_snapshot_id UUID NOT NULL,
            source_kind TEXT NOT NULL,
            source_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            run_id UUID NOT NULL,
            tenant_id UUID NOT NULL,
            canonical_table TEXT NOT NULL,
            canonical_id UUID NOT NULL,
            projected_at TIMESTAMPTZ NOT NULL,
            source_version BIGINT,
            reference_store_id UUID,
            PRIMARY KEY (source_snapshot_id, canonical_table, canonical_id)
        );

        CREATE TABLE data_plane.tombstones (
            tenant_id UUID NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            source_version BIGINT NOT NULL,
            run_id UUID,
            purged_at TIMESTAMPTZ NOT NULL DEFAULT '-infinity',
            first_observed_at TIMESTAMPTZ NOT NULL DEFAULT '-infinity',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, entity_type, entity_id)
        );

        CREATE TABLE data_plane.quarantined_records (
            source_snapshot_id UUID PRIMARY KEY,
            source_kind TEXT NOT NULL,
            source_id TEXT NOT NULL,
            run_id UUID NOT NULL,
            partition_key TEXT NOT NULL,
            quarantined_at TIMESTAMPTZ NOT NULL,
            resolved_at TIMESTAMPTZ
        );

        CREATE TABLE data_plane.transaction_authority (
            transaction_id UUID PRIMARY KEY,
            source_kind TEXT NOT NULL,
            source_snapshot_id UUID NOT NULL
        );

        CREATE TABLE data_plane.place_geography (
            source_snapshot_id UUID PRIMARY KEY,
            source_id TEXT NOT NULL,
            tenant_id UUID NOT NULL,
            store_id UUID NOT NULL,
            city TEXT,
            district TEXT,
            latitude NUMERIC,
            longitude NUMERIC,
            geocode_confidence NUMERIC,
            h3_res_9 TEXT,
            run_id UUID NOT NULL,
            valid_from TIMESTAMPTZ NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL
        );
        """
    )


def _content_sha256(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _insert_settled_utc_order_run(
    connection: Any,
    day: date,
    *,
    name_prefix: str = "orders",
    partition_complete: bool = True,
    source_database: str = "fongniao_prod",
    processed_count: int = 1,
    valid_loaded: int = 1,
    read_labels: Sequence[str] | None = None,
) -> UUID:
    """``read_labels`` names the ``_insert_store_txn`` records the run read.

    It records the digests the pipeline would have recorded for them. Without
    it the run has no digests, like the runs that predate them.
    """
    checksum = None
    if read_labels is not None:
        processed_count = valid_loaded = len(read_labels)
        checksum = aggregate_checksum(
            [f"{_uuid(f'snap:{label}')}:{_content_sha256(label)}" for label in read_labels]
        )
    run_id = _uuid(f"run:{name_prefix}:{day.isoformat()}")
    win_start = _utc_at(day, 0)
    win_end = _utc_at(day + timedelta(days=1), 0)
    connection.execute(
        """
        INSERT INTO data_plane.ingestion_runs (
            run_id, source_database, source_kind, partition_key, status,
            processed_count, valid_loaded, quarantined_count,
            reconciled, partition_complete, window_start, window_end,
            started_at, finished_at, source_checksum, raw_checksum, canonical_checksum
        ) VALUES (%s, %s, 'orders', %s, 'SUCCEEDED', %s, %s, 0, TRUE, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            run_id,
            source_database,
            day.isoformat(),
            processed_count,
            valid_loaded,
            partition_complete,
            win_start,
            win_end,
            win_end,
            win_end + timedelta(minutes=2),
            checksum,
            checksum,
            checksum,
        ),
    )
    return run_id


def _insert_store_txn(
    connection: Any,
    *,
    tenant_id: UUID,
    store_id: UUID,
    run_id: UUID,
    day: date,
    label: str,
    net_amount: float,
    status: str = "succeeded",
    currency: str = "TWD",
    authority_source_kind: str = "orders",
) -> UUID:
    txn_id = _uuid(f"txn:{label}")
    snapshot_id = _uuid(f"snap:{label}")
    event_time = _utc_at(day, 10)
    obs_time = _utc_at(day + timedelta(days=1), 0, 1)
    connection.execute(
        """
        INSERT INTO core.transactions (
            transaction_id, store_id, event_time, observation_time, ingested_at,
            net_amount, currency, transaction_status
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (txn_id, store_id, event_time, obs_time, obs_time, net_amount, currency, status),
    )
    connection.execute(
        """
        INSERT INTO data_plane.transaction_authority (
            transaction_id, source_kind, source_snapshot_id
        ) VALUES (%s, %s, %s)
        """,
        (txn_id, authority_source_kind, snapshot_id),
    )
    connection.execute(
        """
        INSERT INTO data_plane.canonical_lineage (
            source_snapshot_id, source_kind, source_id, content_sha256, run_id, tenant_id,
            canonical_table, canonical_id, projected_at
        ) VALUES (%s, 'orders', %s, %s, %s, %s, 'core.transactions', %s, %s)
        """,
        (
            snapshot_id, label, _content_sha256(label), run_id, tenant_id, txn_id,
            obs_time + timedelta(minutes=1),
        ),
    )
    return txn_id


def _query_observation_inputs(
    client: _PsycopgClient,
    tenant_id: UUID,
) -> tuple[list[dict[str, Any]], dict[tuple[str, date], dict[str, Any]], set[date], dict[tuple[str, date], dict[str, Any]], dict[tuple[str, date], dict[str, Any]], list[dict[str, Any]]]:
    store_rows = client.query(
        "SELECT store_id, source_store_id, store_format_code FROM core.stores "
        "WHERE tenant_id = ? ORDER BY source_store_id",
        (tenant_id,),
    )
    txn_stat_rows = client.query(
        _load_readback().FORECAST_DAILY_TXN_STATS_SQL,
        (tenant_id,),
    )
    settled_dates = {
        row["partition_date"]
        for row in client.query(
            "SELECT DISTINCT partition_date FROM model_ready.order_calendar_day_proofs "
            "WHERE calendar_timezone = 'UTC'"
        )
    }
    store_day_rows = {
        (str(row["store_id"]), row["business_date"]): row
        for row in client.query(
            "SELECT store_id, business_date, daily_net_revenue, transaction_count, "
            "lineage_complete, source_run_complete, source_scope_settled "
            "FROM model_ready.forecast_store_days WHERE calendar_timezone = 'UTC' AND tenant_id = ?",
            (tenant_id,),
        )
    }
    training_list = client.query(
        "SELECT tenant_id, store_id, date, is_training_eligible, exclusion_reason "
        "FROM model_ready.forecast_training_view WHERE tenant_id = ? ORDER BY store_id, date",
        (tenant_id,),
    )
    training_map = {(str(row["store_id"]), row["date"]): row for row in training_list}
    txn_stats = {(str(row["store_id"]), row["utc_date"]): row for row in txn_stat_rows}
    return store_rows, txn_stats, settled_dates, store_day_rows, training_map, training_list


@pytest.mark.requires_live_env
def test_postgresql_forecast_observation_status_having_contract_never_zero_fills_unknown_days(
    intake_blank_db,
) -> None:
    readback = _load_readback()
    tenant_id = _uuid("tenant:obs-status")
    store_id = _uuid("store:obs-status")
    start_day = date(2026, 3, 1)
    total_days = 36
    # Days 0..27: positive revenue (28 days to warm up lag/rolling window)
    # Day 28: valid_zero_net_revenue (succeeded TWD with net_amount=0.0) -> admitted & usable as prior
    # Day 29: positive_revenue (eligible because prior 28 days include Day 28's valid 0.0!)
    # Day 30: failed-only (excluded by HAVING, breaks 28d history)
    # Day 31: refunded-only (excluded by HAVING)
    # Day 32: voided-only (excluded by HAVING)
    # Day 33: unobserved (settled run, 0 transactions, no outage)
    # Day 34: outage (settled run, 0 transactions, isolated outage scenario event)
    # Day 35: missing_transmission (no settled UTC day proof, or unsettled partition_complete=False)
    # Day 36: succeeded USD only (non_twd_only; previously misfiled as failed_or_refunded_only)
    # Day 37: failed + succeeded USD (other_or_mixed_non_revenue)
    # Day 38: partial only (other_or_mixed_non_revenue; never a failure/refund)
    failed_day = start_day + timedelta(days=30)
    refunded_day = start_day + timedelta(days=31)
    voided_day = start_day + timedelta(days=32)
    unobserved_day = start_day + timedelta(days=33)
    outage_day = start_day + timedelta(days=34)
    missing_day = start_day + timedelta(days=35)
    zero_rev_day = start_day + timedelta(days=28)
    post_zero_day = start_day + timedelta(days=29)
    usd_day = start_day + timedelta(days=36)
    mixed_day = start_day + timedelta(days=37)
    partial_day = start_day + timedelta(days=38)

    outage_event = readback.SimulatedScenarioEvent(
        scenario_id="SCN-OUTAGE-PG-001",
        event_id="EVT-OUTAGE-PG-001",
        event_type="outage",
        tenant_id=str(tenant_id),
        store_id=str(store_id),
        effective_from=_utc_at(outage_day, 0),
        effective_until=_utc_at(outage_day + timedelta(days=1), 0),
        injected_at=_utc_at(outage_day, 0),
        expected_observations={"zero_revenue_reason": "DEVICE_OUTAGE"},
    )

    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        connection.execute(
            """
            INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on, source_store_id)
            VALUES (%s, %s, 'laundry', %s, 'OBS-STORE-001')
            """,
            (store_id, tenant_id, date(2025, 1, 1)),
        )
        runs: dict[date, UUID] = {}
        for offset in range(total_days - 1):  # leave missing_day without a run
            day = start_day + timedelta(days=offset)
            runs[day] = _insert_settled_utc_order_run(connection, day, name_prefix="obs")
        for day in (usd_day, mixed_day, partial_day):
            runs[day] = _insert_settled_utc_order_run(connection, day, name_prefix="obs")
        for label, day, status, currency in (
            ("obs-usd", usd_day, "succeeded", "USD"),
            ("obs-mixed-failed", mixed_day, "failed", "TWD"),
            ("obs-mixed-usd", mixed_day, "succeeded", "USD"),
            ("obs-partial", partial_day, "partial", "TWD"),
        ):
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_id,
                run_id=runs[day],
                day=day,
                label=label,
                net_amount=100.0,
                status=status,
                currency=currency,
            )

        for offset in range(28):
            day = start_day + timedelta(days=offset)
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_id,
                run_id=runs[day],
                day=day,
                label=f"obs-pos-{offset}",
                net_amount=120.0 + offset,
            )
        _insert_store_txn(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            run_id=runs[zero_rev_day],
            day=zero_rev_day,
            label="obs-valid-zero",
            net_amount=0.0,
            status="succeeded",
        )
        _insert_store_txn(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            run_id=runs[post_zero_day],
            day=post_zero_day,
            label="obs-post-zero",
            net_amount=150.0,
            status="succeeded",
        )
        _insert_store_txn(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            run_id=runs[failed_day],
            day=failed_day,
            label="obs-failed",
            net_amount=100.0,
            status="failed",
        )
        _insert_store_txn(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            run_id=runs[refunded_day],
            day=refunded_day,
            label="obs-refunded",
            net_amount=100.0,
            status="refunded",
        )
        _insert_store_txn(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            run_id=runs[voided_day],
            day=voided_day,
            label="obs-voided",
            net_amount=100.0,
            status="voided",
        )

        client = _PsycopgClient(connection)
        ModelReadyViewInstaller(client).install()
        store_rows, txn_stats, settled_dates, store_day_rows, training_map, _ = (
            _query_observation_inputs(client, tenant_id)
        )

        assert (str(store_id), zero_rev_day) in store_day_rows
        assert float(store_day_rows[(str(store_id), zero_rev_day)]["daily_net_revenue"]) == 0.0
        assert int(store_day_rows[(str(store_id), zero_rev_day)]["transaction_count"]) == 1
        assert training_map[(str(store_id), zero_rev_day)]["is_training_eligible"] is True
        assert training_map[(str(store_id), post_zero_day)]["is_training_eligible"] is True
        for non_rev_day in (
            failed_day,
            refunded_day,
            voided_day,
            unobserved_day,
            outage_day,
            missing_day,
            usd_day,
            mixed_day,
            partial_day,
        ):
            assert (str(store_id), non_rev_day) not in store_day_rows
            assert (str(store_id), non_rev_day) not in training_map

        report = readback.classify_forecast_store_day_observations(
            store_inventory=store_rows,
            first_utc_date=start_day,
            last_utc_date=partial_day,
            daily_txn_stats=txn_stats,
            settled_utc_dates=settled_dates,
            store_day_rows=store_day_rows,
            training_rows=training_map,
            scenario_events=[outage_event],
        )
        assert report["unknown_zero_filled_count"] == 0
        assert report["totals_by_status"] == {
            "positive_revenue": 29,
            "valid_zero_net_revenue": 1,
            "failed_or_refunded_only": 3,
            "non_twd_only": 1,
            "other_or_mixed_non_revenue": 2,
            "unobserved": 1,
            "missing_transmission": 1,
            "outage": 1,
        }
        gaps = {
            gap["date"]: gap for gap in report["per_store"][str(store_id)]["gap_days"]
        }
        assert gaps[usd_day.isoformat()]["status"] == "non_twd_only"
        assert gaps[usd_day.isoformat()]["non_revenue_reason_counts"] == {
            "failed": 0,
            "refunded_or_voided": 0,
            "non_twd_succeeded": 1,
            "other_status": 0,
        }
        assert gaps[mixed_day.isoformat()]["status"] == "other_or_mixed_non_revenue"
        assert gaps[mixed_day.isoformat()]["non_revenue_reason_counts"]["failed"] == 1
        assert gaps[mixed_day.isoformat()]["non_revenue_reason_counts"]["non_twd_succeeded"] == 1
        assert gaps[partial_day.isoformat()]["status"] == "other_or_mixed_non_revenue"
        assert gaps[partial_day.isoformat()]["non_revenue_reason_counts"]["other_status"] == 1
        assert gaps[failed_day.isoformat()]["status"] == "failed_or_refunded_only"

        # An unsettled partition (partition_complete=False) with an ingested
        # transaction must also be classified as missing_transmission and never eligible.
        with connection.transaction(force_rollback=True):
            unsettled_run = _insert_settled_utc_order_run(
                connection,
                missing_day,
                name_prefix="obs-unsettled",
                partition_complete=False,
            )
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_id,
                run_id=unsettled_run,
                day=missing_day,
                label="obs-unsettled-txn",
                net_amount=180.0,
            )
            s_rows, t_stats, s_dates, sd_rows, tr_map, _ = _query_observation_inputs(client, tenant_id)
            assert tr_map[(str(store_id), missing_day)]["is_training_eligible"] is False
            assert tr_map[(str(store_id), missing_day)]["exclusion_reason"] == "SOURCE_RUN_NOT_COMPLETE"
            unsettled_report = readback.classify_forecast_store_day_observations(
                store_inventory=s_rows,
                first_utc_date=start_day,
                last_utc_date=partial_day,
                daily_txn_stats=t_stats,
                settled_utc_dates=s_dates,
                store_day_rows=sd_rows,
                training_rows=tr_map,
                scenario_events=[outage_event],
            )
            assert unsettled_report["totals_by_status"]["missing_transmission"] == 1
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                PostgresModelReadySource(client).load(
                    MODEL_SPECS["forecastops"],
                    DataBounds(_utc_at(missing_day, 0), _utc_at(missing_day + timedelta(days=1), 0), 100),
                )


@pytest.mark.requires_live_env
def test_postgresql_forecast_24w_vs_180d_counterexample_segment_and_snapshot_idempotency(
    intake_blank_db,
    tmp_path: Path,
) -> None:
    readback = _load_readback()
    tenant_id = _uuid("tenant:seg24w")
    store_24w = _uuid("store:24w-sufficient")
    store_180d = _uuid("store:180d-counterexample")
    store_gapped = _uuid("store:gapped-vending")
    start_day = date(2026, 1, 1)
    total_days = 210
    end_day = start_day + timedelta(days=total_days - 1)  # 2026-07-29
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(_utc_at(start_day, 0), _utc_at(end_day + timedelta(days=1), 0), 100_000)

    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        for sid, fmt, code in (
            (store_24w, "laundry", "SEG-STORE-001-24W"),
            (store_180d, "laundry", "SEG-STORE-002-180D"),
            (store_gapped, "vending", "SEG-STORE-003-GAP"),
        ):
            connection.execute(
                """
                INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on, source_store_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (sid, tenant_id, fmt, date(2025, 1, 1), code),
            )

        runs: dict[date, UUID] = {}
        for offset in range(total_days):
            day = start_day + timedelta(days=offset)
            gap = {50: "usd-", 100: "fail-", 150: "refund-"}.get(offset, "")
            runs[day] = _insert_settled_utc_order_run(
                connection, day, name_prefix="seg24w",
                read_labels=(
                    f"a-{offset}", *((f"b-{offset}",) if offset >= 30 else ()), f"c-{gap}{offset}",
                ),
            )
            # Store A (210 days): sufficient for true 168d contiguous 24w window (182 eligible rows -> 15 w24 rows)
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_24w,
                run_id=runs[day],
                day=day,
                label=f"a-{offset}",
                net_amount=500.0 + offset,
            )
            # Store B (180 days): counterexample (152 eligible rows -> 0 w24 rows)
            if offset >= 30:
                _insert_store_txn(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_180d,
                    run_id=runs[day],
                    day=day,
                    label=f"b-{offset}",
                    net_amount=400.0 + offset,
                )
            # Store C (vending, 210d span with failed-only & refunded-only gaps splitting runs < 168d)
            if offset == 50:
                _insert_store_txn(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_gapped,
                    run_id=runs[day],
                    day=day,
                    label=f"c-usd-{offset}",
                    net_amount=300.0,
                    currency="USD",
                )
            elif offset == 100:
                _insert_store_txn(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_gapped,
                    run_id=runs[day],
                    day=day,
                    label=f"c-fail-{offset}",
                    net_amount=300.0,
                    status="failed",
                )
            elif offset == 150:
                _insert_store_txn(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_gapped,
                    run_id=runs[day],
                    day=day,
                    label=f"c-refund-{offset}",
                    net_amount=300.0,
                    status="refunded",
                )
            else:
                _insert_store_txn(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_gapped,
                    run_id=runs[day],
                    day=day,
                    label=f"c-{offset}",
                    net_amount=300.0 + offset,
                )

        client = _PsycopgClient(connection)
        source = PostgresModelReadySource(client)
        snapshot_db = tmp_path / "forecast_snapshots.sqlite3"

        def _execute_pipeline(run_id: str) -> tuple[dict[str, Any], dict[str, Any], str, int]:
            ModelReadyViewInstaller(client).install()
            s_rows, t_stats, s_dates, sd_rows, tr_map, tr_list = _query_observation_inputs(
                client, tenant_id
            )
            obs_report = readback.classify_forecast_store_day_observations(
                store_inventory=s_rows,
                first_utc_date=start_day,
                last_utc_date=end_day,
                daily_txn_stats=t_stats,
                settled_utc_dates=s_dates,
                store_day_rows=sd_rows,
                training_rows=tr_map,
            )
            inv = source.inventory(spec)
            assert inv.ready is True
            assert inv.blocked_reason is None
            assert inv.quality_measured_row_count == inv.labeled_row_count > 0
            loaded = source.load(spec, bounds)
            assert {row["confidence"] for row in loaded.rows} == {1.0}
            expanded = expand_forecast_horizon_rows(loaded.rows)
            readback._verify_24w_contiguous_windows(loaded.rows, expanded)
            snapshot_as_of = max(r["label_maturity_time"] for r in expanded)
            prepared = prepare_model_rows(spec, replace(loaded, as_of_time=snapshot_as_of))
            seg_report = readback.build_forecast_segment_quality_report(
                model_spec=spec,
                store_inventory=s_rows,
                observation_report=obs_report,
                training_rows=tr_list,
                expanded_rows=expanded,
            )
            engine = SqliteEngine(snapshot_db)
            try:
                doc_store = SqliteDocumentStore(engine)
                materializer = DatasetSnapshotMaterializer(
                    DurableLearningHubRepository(doc_store),
                    DocumentStoreLineageRecorder(doc_store),
                )
                mat = materializer.materialize(
                    [row.mapping for row in prepared],
                    run_id=run_id,
                    require_training_eligible=True,
                    materialized_at=snapshot_as_of,
                )
                lineage_count = len(DocumentStoreLineageRecorder(doc_store).list_all())
            finally:
                engine.close()
            return obs_report, seg_report, mat.snapshot.dataset_snapshot_id, lineage_count

        obs_1, seg_1, snap_id_1, lin_count_1 = _execute_pipeline("pg-run-1")
        assert obs_1["unknown_zero_filled_count"] == 0
        assert seg_1["thresholds"]["thresholds_relaxed"] is False
        assert seg_1["by_horizon"]["4"]["row_count"] > 0
        assert seg_1["by_horizon"]["8"]["row_count"] > 0
        assert seg_1["by_horizon"]["12"]["row_count"] > 0
        assert seg_1["by_horizon"]["24"]["row_count"] == 15
        assert seg_1["by_horizon"]["24"]["stores_with_rows"] == 1

        by_code = {entry["source_store_id"]: entry for entry in seg_1["per_store"]}
        assert by_code["SEG-STORE-001-24W"]["eligible_daily_rows"] == 182
        assert by_code["SEG-STORE-001-24W"]["horizon_rows_by_weeks"]["24"] == 15
        assert by_code["SEG-STORE-001-24W"]["meets_24w_contiguous_168d"] is True
        assert by_code["SEG-STORE-001-24W"]["meets_minimum_segment_rows"] is True
        assert by_code["SEG-STORE-001-24W"]["gap_reasons"] == []

        assert by_code["SEG-STORE-002-180D"]["eligible_daily_rows"] == 152
        assert by_code["SEG-STORE-002-180D"]["horizon_rows_by_weeks"]["24"] == 0
        assert "HISTORY_SHORTER_THAN_168_ELIGIBLE_DAYS" in by_code["SEG-STORE-002-180D"]["gap_reasons"]

        assert by_code["SEG-STORE-003-GAP"]["horizon_rows_by_weeks"]["24"] == 0
        assert (
            "FAILED_OR_REFUNDED_ONLY_GAPS_SPLIT_CONTIGUOUS_WINDOW"
            in by_code["SEG-STORE-003-GAP"]["gap_reasons"]
        )
        assert (
            "NON_TWD_ONLY_GAPS_SPLIT_CONTIGUOUS_WINDOW"
            in by_code["SEG-STORE-003-GAP"]["gap_reasons"]
        )
        assert by_code["SEG-STORE-003-GAP"]["observation_status_counts"]["non_twd_only"] == 1
        assert by_code["SEG-STORE-003-GAP"]["observation_status_counts"]["failed_or_refunded_only"] == 2
        assert seg_1["by_store_format"]["laundry"]["stores_with_24w"] == 1
        assert seg_1["by_store_format"]["vending"]["stores_with_24w"] == 0

        # Idempotent rerun produces identical counts, same snapshot ID, and 1 lineage record.
        obs_2, seg_2, snap_id_2, lin_count_2 = _execute_pipeline("pg-run-2")
        assert snap_id_1 == snap_id_2
        assert lin_count_1 == lin_count_2 == 1
        assert obs_1 == obs_2
        assert seg_1 == seg_2

        # Durable reload check across engine reopen.
        reopen_engine = SqliteEngine(snapshot_db)
        try:
            reopen_store = SqliteDocumentStore(reopen_engine)
            reloaded = DatasetSnapshotMaterializer(
                DurableLearningHubRepository(reopen_store),
                DocumentStoreLineageRecorder(reopen_store),
            ).get(snap_id_1)
        finally:
            reopen_engine.close()
        assert reloaded is not None
        assert reloaded.snapshot.dataset_snapshot_id == snap_id_1

        # Negative/fail-closed PostgreSQL checks:
        # 1) Wrong source (non-orders authority) must never become training eligible.
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.transaction_authority SET source_kind = 'device_log' "
                "WHERE transaction_id = %s",
                (_uuid("txn:a-180"),),
            )
            row = client.query_one(
                "SELECT is_training_eligible, exclusion_reason FROM model_ready.forecast_training_view "
                "WHERE tenant_id = ? AND store_id = ? AND date = ?",
                (tenant_id, store_24w, start_day + timedelta(days=180)),
            )
            assert row is not None
            assert row["is_training_eligible"] is False
            assert row["exclusion_reason"] == "SOURCE_RUN_NOT_COMPLETE"

        # 2) Immature label (future label_maturity_time > CURRENT_TIMESTAMP) is refused.
        with connection.transaction(force_rollback=True):
            db_now = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
            future_day = end_day + timedelta(days=1)
            future_run = _uuid(f"run:future:{future_day.isoformat()}")
            win_start = _utc_at(future_day, 0)
            win_end = _utc_at(future_day + timedelta(days=1), 0)
            connection.execute(
                """
                INSERT INTO data_plane.ingestion_runs (
                    run_id, source_database, source_kind, partition_key, status,
                    processed_count, valid_loaded, quarantined_count,
                    reconciled, partition_complete, window_start, window_end,
                    started_at, finished_at
                ) VALUES (%s, 'fongniao_prod', 'orders', %s, 'SUCCEEDED', 1, 1, 0, TRUE, TRUE, %s, %s, %s, %s)
                """,
                (
                    future_run,
                    future_day.isoformat(),
                    win_start,
                    win_end,
                    db_now + timedelta(hours=1),
                    db_now + timedelta(hours=2),
                ),
            )
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_24w,
                run_id=future_run,
                day=future_day,
                label="future-label",
                net_amount=999.0,
            )
            future_row = client.query_one(
                "SELECT is_training_eligible, exclusion_reason FROM model_ready.forecast_training_view "
                "WHERE tenant_id = ? AND store_id = ? AND date = ?",
                (tenant_id, store_24w, future_day),
            )
            assert future_row is not None
            assert future_row["is_training_eligible"] is False
            assert future_row["exclusion_reason"] == "LABEL_NOT_MATURE"

        # 3) Blocked view contract fails closed in PostgresModelReadySource.load.
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE model_ready.view_contracts SET contract_state = 'BLOCKED', "
                "training_enabled = FALSE, blocked_reason = 'TEST_BLOCKED' "
                "WHERE relation_name = 'model_ready.forecast_training_view'"
            )
            with pytest.raises(ModelReadyDataError, match="TEST_BLOCKED"):
                source.load(spec, bounds)


_SUPERSEDED_VIEW_VERSIONS = {
    "forecastops": ("forecast-training-view-v4", "forecast-training-view-v3"),
    "listing_property_avm": (
        "listing-property-valuation-view-v2",
        "listing-property-valuation-view-v1",
    ),
}


def _install_view_projection(
    client: _PsycopgClient, *, score: str, versions: dict[str, tuple[str, str]] | None = None
) -> None:
    """Install SQL whose listing scores are the constant ``score``.

    ``versions`` relabels the views as superseded ones and gives Forecast the
    same unmeasured constant; the current Forecast measurement is never replaced.
    """
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    for column in ("confidence", "data_quality_score"):
        unknown = f"NULL::double precision AS {column}"
        assert sql.count(unknown) == 1
        sql = sql.replace(unknown, f"{score}::double precision AS {column}")
    if versions:
        measured = re.compile(r"CASE WHEN window_digest_evidence_complete.*?END AS confidence", re.S)
        sql, replaced = measured.subn(f"{score}::double precision AS confidence", sql)
        assert replaced == 1
    for current, superseded in (versions or {}).values():
        assert sql.count(f"'{current}'") == 2
        sql = sql.replace(f"'{current}'", f"'{superseded}'")
    client.execute(sql)
    client.execute(
        "UPDATE model_ready.view_contracts SET installer_sha256 = ?",
        (hashlib.sha256(sql.encode()).hexdigest(),),
    )


@pytest.mark.requires_live_env
def test_postgresql_quality_projection_preserves_unknown_through_loader_and_snapshot(intake_blank_db) -> None:
    """Succeeded, reconciled runs without digests measure no Forecast confidence.

    The same rows are measured and admitted once the runs carry their digests;
    the official-sale source measures neither score.
    """
    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        # Minimal official-sale inputs, matching the columns the canonical view consumes.
        connection.execute("""
            CREATE SCHEMA external_data;
            CREATE TABLE external_data.real_estate_ingestion_runs AS SELECT
                'official-run'::text AS run_id, '25119'::text AS dataset_id,
                'tw_moi_lvr_land_a'::text AS source_id,
                'government-open-data-license-v1'::text AS license_id,
                'official-v1'::text AS parser_version, repeat('a', 64)::text AS schema_sha256,
                ('tw_moi_lvr_land_a:sha256:' || repeat('b', 64))::text AS source_snapshot_id,
                '2026-06-01T00:00:00Z'::timestamptz AS fetched_at, 'SUCCEEDED'::text AS status;
            CREATE TABLE external_data.real_estate_transactions AS SELECT
                'official-run'::text AS last_seen_run_id, 'sale-1'::text AS transaction_id,
                'tw_moi_lvr_land_a'::text AS source_id, 'taipei-2026'::text AS authority_partition,
                'record-1'::text AS source_record_id, 'variant-1'::text AS source_variant_id,
                2000 AS completion_year, 1 AS completion_month,
                '2000-01-01'::date AS completion_date, '2026-05-01'::date AS transaction_date,
                NULL::boolean AS has_elevator, 'Taipei'::text AS municipality,
                'Xinyi'::text AS district, 'land-and-building'::text AS transaction_target,
                10000000::numeric AS total_price_twd, 20::numeric AS land_area_sqm,
                80::numeric AS building_area_sqm, 2 AS room_count, 1 AS hall_count,
                1 AS bathroom_count, 'apartment'::text AS building_type,
                'residential'::text AS main_use, 'concrete'::text AS main_material,
                NULL::numeric AS parking_area_sqm;
        """)
        tenant, store = _uuid("tenant:quality"), _uuid("store:quality")
        connection.execute(
            "INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on) "
            "VALUES (%s, %s, 'laundry', '2025-01-01')", (store, tenant),
        )
        start = date(2026, 1, 1)
        for offset in range(70):
            day = start + timedelta(days=offset)
            run = _insert_settled_utc_order_run(connection, day, name_prefix="quality")
            _insert_store_txn(connection, tenant_id=tenant, store_id=store, run_id=run,
                              day=day, label=f"quality-{offset}", net_amount=100.0)
        client = _PsycopgClient(
            connection,
            verification_connection_factory=lambda timeout_ms: intake_blank_db.connect(
                autocommit=False,
                connect_timeout=max(1, (int(timeout_ms) + 999) // 1000),
            ),
        )
        source = PostgresModelReadySource(client)
        bounds = DataBounds(_utc_at(start), datetime(2026, 7, 1, tzinfo=UTC), 1000)
        keys = ("forecastops", "listing_property_avm")

        # An installation that predates this contract still reports 1.0 as if it
        # were measured. The loader must refuse it until the views are reinstalled.
        _install_view_projection(client, score="1.0", versions=_SUPERSEDED_VIEW_VERSIONS)
        for key in keys:
            spec = MODEL_SPECS[key]
            _, superseded = _SUPERSEDED_VIEW_VERSIONS[key]
            assert client.query(
                f"SELECT DISTINCT view_version, confidence FROM {spec.relation} "
                "WHERE is_training_eligible"
            ) == [{"view_version": superseded, "confidence": 1.0}]
            stale = source.inventory(spec)
            assert stale.contract_version == superseded
            assert stale.blocked_reason == "MODEL_READY_CONTRACT_VERSION_MISMATCH"
            assert not stale.loadable and not stale.ready
            with pytest.raises(ModelReadyDataError, match="CONTRACT_VERSION_MISMATCH"):
                source.load(spec, bounds)
            # Relabelling only the registry row does not admit the old view body.
            with connection.transaction(force_rollback=True):
                client.execute(
                    "UPDATE model_ready.view_contracts SET view_version = ? WHERE relation_name = ?",
                    (spec.expected_view_version, spec.relation),
                )
                assert source.inventory(spec).total_row_count == 0
                with pytest.raises(ModelReadyDataError, match="not trainable"):
                    source.load(spec, bounds)

        # A source that did measure zero stays zero and counts as measured.
        with connection.transaction(force_rollback=True):
            _install_view_projection(client, score="0.0")
            spec = MODEL_SPECS["listing_property_avm"]
            zero = source.inventory(spec)
            assert zero.ready and zero.blocked_reason is None
            assert zero.quality_measured_row_count == zero.labeled_row_count > 0
            assert {row["confidence"] for row in source.load(spec, bounds).rows} == {0.0}

        ModelReadyViewInstaller(client).install()
        for key in keys:
            unknown = source.inventory(MODEL_SPECS[key])
            assert unknown.contract_version == MODEL_SPECS[key].expected_view_version
            assert unknown.loadable and unknown.labeled_row_count > 0
            assert unknown.quality_measured_row_count == 0
            assert not unknown.ready
            # The canonical installer's own upsert does not look like a replacement.
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                assert source.inventory(MODEL_SPECS[key]) == unknown
            assert unknown.blocked_reason == "MODEL_READY_QUALITY_UNMEASURED"
        for key, unknown_fields in (
            ("forecastops", ("confidence",)),
            ("listing_property_avm", ("data_quality_score", "confidence")),
        ):
            spec = MODEL_SPECS[key]
            loaded = source.load(spec, bounds)
            assert loaded.rows
            for field in unknown_fields:
                assert {row[field] for row in loaded.rows} == {None}
            prepared = prepare_model_rows(spec, loaded)
            materializer = DatasetSnapshotMaterializer(InMemoryLearningHubRepository())
            records = [model_ready_record_from_mapping(row.mapping) for row in prepared]
            for field in unknown_fields:
                assert {getattr(record, field) for record in records} == {None}
            with pytest.raises(DatasetQualityAdmissionError, match="missing quality fields"):
                materializer.materialize(records, run_id=f"unknown-{key}")
            if key == "forecastops":
                continue  # Its measurement comes from the database, below.
            # Explicitly measured fixture scores exercise the same loader's output
            # mapping, not evidence that the official source measured these values.
            for measured in (0.0, 0.25):
                measured_loaded = replace(loaded, rows=tuple(
                    {**row, **{field: measured for field in unknown_fields}} for row in loaded.rows
                ))
                measured_prepared = prepare_model_rows(spec, measured_loaded)
                measured_mappings = [row.mapping for row in measured_prepared]
                measured_snapshot = materializer.materialize(
                    measured_mappings,
                    dataset_snapshot_id=_content_snapshot_id(_snapshot_payload(measured_mappings)),
                    run_id=f"measured-{key}-{measured}",
                ).snapshot
                for field in unknown_fields:
                    assert {getattr(record, field) for record in measured_snapshot.records} == {measured}

        # Each run read exactly its own order; record what the pipeline would have.
        for offset in range(70):
            label = f"quality-{offset}"
            checksum = aggregate_checksum([f"{_uuid(f'snap:{label}')}:{_content_sha256(label)}"])
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET source_checksum = %s, raw_checksum = %s, "
                "canonical_checksum = %s WHERE run_id = %s",
                (checksum, checksum, checksum,
                 _uuid(f"run:quality:{(start + timedelta(days=offset)).isoformat()}")),
            )
        spec = MODEL_SPECS["forecastops"]
        measured_inventory = source.inventory(spec)
        assert measured_inventory.ready and measured_inventory.blocked_reason is None
        assert measured_inventory.quality_measured_row_count == measured_inventory.labeled_row_count == 42
        prepared = prepare_model_rows(spec, source.load(spec, bounds))
        admitted = DatasetSnapshotMaterializer(InMemoryLearningHubRepository()).materialize(
            [row.mapping for row in prepared], run_id="measured-forecastops",
            require_training_eligible=True,
        ).snapshot
        assert {record.confidence for record in admitted.records} == {1.0}


@pytest.mark.requires_live_env
def test_postgresql_forecast_confidence_counts_only_the_tenants_own_snapshots(intake_blank_db) -> None:
    """Daily runs read both tenants; one more run read only the second tenant."""
    tenants = {name: (_uuid(f"tenant:mixed-{name}"), _uuid(f"store:mixed-{name}")) for name in "ab"}
    start, days = date(2026, 3, 1), 29
    target = start + timedelta(days=days - 1)
    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        for tenant, store in tenants.values():
            connection.execute(
                "INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on) "
                "VALUES (%s, %s, 'laundry', '2025-01-01')", (store, tenant),
            )
        runs = {}
        for offset in range(days):
            day = start + timedelta(days=offset)
            runs[offset] = _insert_settled_utc_order_run(
                connection, day, name_prefix="mixed", read_labels=(f"mixed-a-{offset}", f"mixed-b-{offset}"),
            )
            for name, (tenant, store) in tenants.items():
                _insert_store_txn(connection, tenant_id=tenant, store_id=store, run_id=runs[offset],
                                  day=day, label=f"mixed-{name}-{offset}", net_amount=100.0)
        only_b = _insert_settled_utc_order_run(
            connection, target, name_prefix="mixed-only-b", read_labels=("mixed-only-b",),
        )
        _insert_store_txn(connection, tenant_id=tenants["b"][0], store_id=tenants["b"][1], run_id=only_b,
                          day=target, label="mixed-only-b", net_amount=100.0)
        client = _PsycopgClient(connection)
        ModelReadyViewInstaller(client).install()

        def measured() -> dict[str, tuple[Any, ...]]:
            return {
                name: connection.execute(
                    "SELECT cardinality(source_snapshot_ids), confidence, is_training_eligible, "
                    "exclusion_reason FROM model_ready.forecast_training_view "
                    "WHERE tenant_id = %s AND date = %s", (tenant, target),
                ).fetchone()
                for name, (tenant, _store) in tenants.items()
            }

        clean = {"a": (29, 1.0, True, None), "b": (30, 1.0, True, None)}
        assert measured() == clean
        disagree = "UPDATE data_plane.ingestion_runs SET raw_checksum = repeat('f', 64) WHERE run_id = %s"
        with connection.transaction(force_rollback=True):
            connection.execute(disagree, (only_b,))
            assert measured() == {
                "a": clean["a"], "b": (30, 29 / 30, False, "SOURCE_DIGEST_MISMATCH"),
            }
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET raw_checksum = NULL WHERE run_id = %s", (only_b,)
            )
            assert measured() == {"a": clean["a"], "b": (30, None, True, None)}
        # A shared run's digest covers both tenants, so neither can rely on it.
        with connection.transaction(force_rollback=True):
            connection.execute(disagree, (runs[5],))
            assert measured() == {
                "a": (29, 28 / 29, False, "SOURCE_DIGEST_MISMATCH"),
                "b": (30, 29 / 30, False, "SOURCE_DIGEST_MISMATCH"),
            }


def _install_inventory_relation(
    client: _PsycopgClient,
    spec: Any,
    *,
    sleep_seconds: float,
    installer_sha256: str | None = "a" * 64,
    quality: str = "NULL",
    empty: bool = False,
    copies: int = 1,
) -> None:
    """``copies`` labeled rows behind a view that takes ``sleep_seconds`` to read."""
    values = {
        "view_name": f"'{spec.relation.split('.')[1]}'::text",
        "view_version": f"'{spec.expected_view_version}'::text",
        "is_training_eligible": "TRUE",
        "source_snapshot_ids": "ARRAY['snapshot-1']::text[]",
        spec.temporal_column: "DATE '2026-01-01'",
        spec.label_column: "100::double precision",
        "data_quality_score": f"{quality}::double precision",
        "confidence": f"{quality}::double precision",
    }
    columns = ", ".join(
        f"{values.get(name, 'NULL::text')} AS {name}" for name in spec.required_columns
    )
    client.execute(
        "CREATE SCHEMA IF NOT EXISTS model_ready; "
        "CREATE TABLE IF NOT EXISTS model_ready.view_contracts (relation_name text, "
        "view_version text, contract_state text, training_enabled boolean, "
        "blocked_reason text, installer_sha256 text); "
        "TRUNCATE model_ready.view_contracts; "
        f"CREATE OR REPLACE VIEW {spec.relation} AS SELECT {columns} "
        f"FROM (SELECT pg_sleep({sleep_seconds}) OFFSET 0) AS slow, generate_series(1, {copies})"
        + (" WHERE FALSE" if empty else "")
    )
    client.execute(
        "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', TRUE, NULL, ?)",
        (spec.relation, spec.expected_view_version, installer_sha256),
    )


def _statement_timeout(client: Any) -> str:
    return client.query_one("SELECT current_setting('statement_timeout') AS value")["value"]


@pytest.mark.requires_live_env
def test_postgresql_inventory_timeout_fails_and_leaves_connection_settings_alone(
    intake_blank_db,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    with intake_blank_db.connect() as connection:
        client = _PsycopgClient(connection)
        client.execute("SET statement_timeout = '45s'")
        bounded = PostgresModelReadySource(client, inventory_timeout_ms=200)

        # A timed-out statistics query is a failure, never a zero-row inventory,
        # and the loader inherits the same refusal.
        _install_inventory_relation(client, spec, sleep_seconds=30)
        with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
            bounded.inventory(spec)
        assert _statement_timeout(client) == "45s"
        bounds = DataBounds(_utc_at(date(2026, 1, 1)), _utc_at(date(2026, 2, 1)), 10)
        with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
            bounded.load(spec, bounds)
        with client.transaction():
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
                bounded.inventory(spec)
            assert _statement_timeout(client) == "45s"

        # A caller's stricter limit is not loosened by the default ceiling.
        client.execute("SET statement_timeout = '150ms'")
        with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
            PostgresModelReadySource(client).inventory(spec)
        assert _statement_timeout(client) == "150ms"

        # Success inside a caller-owned transaction also restores the setting,
        # and the limit does not reach the caller's later statements.
        client.execute("SET statement_timeout = 0")
        _install_inventory_relation(client, spec, sleep_seconds=0)
        with client.transaction():
            assert bounded.inventory(spec).total_row_count == 1
            assert _statement_timeout(client) == "0"
            client.query("SELECT pg_sleep(0.4)")

        # Any other database error keeps its own identity.
        client.execute(
            f"CREATE OR REPLACE VIEW {spec.relation} AS "
            + client.query_one("SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,))[
                "body"
            ].rstrip("; ")
            + " WHERE 1 / (random() * 0)::integer = 1"
        )
        with pytest.raises(Exception, match="division by zero") as failure:
            bounded.inventory(spec)
        assert not isinstance(failure.value, ModelReadyDataError)


@pytest.mark.requires_live_env
def test_postgresql_engine_inventory_is_bounded_and_returns_a_clean_pooled_connection(
    intake_blank_db,
) -> None:
    """The production engine opens one transaction per call unless they are bound."""
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from shared.infrastructure.persistence import postgresql

    spec = MODEL_SPECS["forecastops"]
    with intake_blank_db.connect() as connection:
        _install_inventory_relation(_PsycopgClient(connection), spec, sleep_seconds=30)
    pool = ConnectionPool(
        make_conninfo(**{**intake_blank_db.server.admin_params, "dbname": intake_blank_db.dbname}),
        min_size=1, max_size=1, kwargs={"row_factory": dict_row}, open=True,
    )
    engine = postgresql.PostgresEngine(
        "postgresql://isolated@127.0.0.1/isolated",
        pool=pool, bootstrap=False, validate_schema=False,
    )
    try:
        with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
            PostgresModelReadySource(engine, inventory_timeout_ms=200).inventory(spec)
        assert _statement_timeout(engine) == "0"
        # The same pooled connection then serves a complete inventory.
        with intake_blank_db.connect() as connection:
            _install_inventory_relation(
                _PsycopgClient(connection), spec, sleep_seconds=0, installer_sha256="1" * 64
            )
        inventory = PostgresModelReadySource(engine, inventory_timeout_ms=10_000).inventory(spec)
        assert (inventory.installer_sha256, inventory.total_row_count) == ("1" * 64, 1)
        assert _statement_timeout(engine) == "0"
    finally:
        pool.close()


# Every count that only the statistics statement can observe. None means it did not run.
_MEASURED_COUNTS = (
    "total_row_count",
    "ineligible_row_count",
    "unknown_eligibility_row_count",
    "eligible_unlabeled_row_count",
    "quality_measured_row_count",
)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("model_key", ("forecastops", "avm", "sitescore", "heatzone"))
def test_postgresql_inventory_keeps_installer_digest_and_count_state(
    intake_blank_db, model_key: str
) -> None:
    """A serialized inventory says what was installed and whether rows were counted."""
    spec = MODEL_SPECS[model_key]
    bounds = DataBounds(_utc_at(date(2026, 1, 1)), _utc_at(date(2026, 2, 1)), 10)
    first, second = "1" * 64, "2" * 64
    contracts = "model_ready.view_contracts"
    with intake_blank_db.connect() as connection:
        client = _PsycopgClient(
            connection,
            verification_connection_factory=lambda timeout_ms: intake_blank_db.connect(
                autocommit=False,
                connect_timeout=max(1, (int(timeout_ms) + 999) // 1000),
            ),
        )
        source = PostgresModelReadySource(client)

        def read() -> dict[str, Any]:
            # Reading back needs no write privilege anywhere on its path.
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                return json.loads(json.dumps(source.inventory(spec).to_dict()))

        def read_fixed(isolation: str) -> dict[str, Any]:
            with connection.transaction():
                connection.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                return json.loads(json.dumps(source.inventory(spec).to_dict()))

        def refused(change: str, reason: str, *, digest: str | None, version: str | None) -> None:
            _install_inventory_relation(client, spec, sleep_seconds=0, installer_sha256=first)
            with connection.transaction(force_rollback=True):
                client.execute(change)
                item = read()
                assert item["blocked_reason"] == reason
                assert item["installer_sha256"] == digest
                assert item["contract_version"] == version
                assert {item[name] for name in _MEASURED_COUNTS} == {None}
                assert item["exclusion_reason_counts"] is None
                assert item["temporal_min"] is item["temporal_max"] is None
                assert item["ready"] is False
                with pytest.raises(ModelReadyDataError, match=reason):
                    source.load(spec, bounds)

        # Two lawful installations differ in their digest and in nothing else.
        observed = []
        for digest in (first, second):
            _install_inventory_relation(
                client, spec, sleep_seconds=0, installer_sha256=digest, quality="0.5"
            )
            observed.append(read())
            assert len(source.load(spec, bounds).rows) == 1
        assert [item.pop("installer_sha256") for item in observed] == [first, second]
        assert observed[0] == observed[1]
        for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            fixed_item = read_fixed(isolation)
            assert fixed_item["installer_sha256"] == second
            assert fixed_item["contract_version"] == spec.expected_view_version
            assert fixed_item["ready"] is True and fixed_item["blocked_reason"] is None
            assert [fixed_item[name] for name in _MEASURED_COUNTS] == [1, 0, 0, 0, 1]
            assert fixed_item["temporal_min"] == fixed_item["temporal_max"] == "2026-01-01"
        with_row = observed[0]
        assert with_row["contract_version"] == spec.expected_view_version
        assert with_row["ready"] is True and with_row["blocked_reason"] is None
        assert [with_row[name] for name in _MEASURED_COUNTS] == [1, 0, 0, 0, 1]
        assert with_row["temporal_min"] == with_row["temporal_max"] == "2026-01-01"

        # Counted and unmeasured is not the same as never counted.
        _install_inventory_relation(client, spec, sleep_seconds=0, installer_sha256=first)
        unmeasured = read()
        assert unmeasured["blocked_reason"] == "MODEL_READY_QUALITY_UNMEASURED"
        assert unmeasured["installer_sha256"] == first
        assert [unmeasured[name] for name in _MEASURED_COUNTS] == [1, 0, 0, 0, 0]

        # Counted and empty: real zeros, no period, still tied to its installation.
        client.execute(f"DROP VIEW {spec.relation}")
        _install_inventory_relation(
            client, spec, sleep_seconds=0, installer_sha256=second, empty=True
        )
        empty = read()
        assert empty["installer_sha256"] == second
        assert empty["blocked_reason"] is None and empty["ready"] is False
        assert [empty[name] for name in _MEASURED_COUNTS] == [0, 0, 0, 0, 0]
        assert empty["temporal_min"] is empty["temporal_max"] is None
        with pytest.raises(ModelReadyDataError, match="missing eligible labeled rows"):
            source.load(spec, bounds)

        # Never counted: every refusal keeps what the registry did state.
        version = spec.expected_view_version
        for change, reason, digest, stated in (
            (f"DROP TABLE {contracts}", "MODEL_READY_CONTRACT_REGISTRY_MISSING", None, None),
            (f"DELETE FROM {contracts}", "MODEL_READY_CONTRACT_NOT_REGISTERED", None, None),
            (f"UPDATE {contracts} SET view_version = 'other'",
             "MODEL_READY_CONTRACT_VERSION_MISMATCH", first, "other"),
            (f"UPDATE {contracts} SET view_version = 'other', installer_sha256 = 'not-a-digest'",
             "MODEL_READY_CONTRACT_VERSION_MISMATCH", None, "other"),
            (f"UPDATE {contracts} SET installer_sha256 = NULL",
             "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", None, version),
            (f"UPDATE {contracts} SET installer_sha256 = repeat('A', 64)",
             "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", None, version),
            (f"UPDATE {contracts} SET training_enabled = FALSE, blocked_reason = 'TEST_DISABLED'",
             "TEST_DISABLED", first, version),
            (f"UPDATE {contracts} SET contract_state = 'BLOCKED'",
             "MODEL_READY_CONTRACT_BLOCKED", first, version),
            (f"DROP VIEW {spec.relation}", "MODEL_READY_RELATION_MISSING", first, version),
            (f"ALTER VIEW {spec.relation} RENAME COLUMN {spec.label_column} TO renamed_label",
             "MODEL_READY_COLUMNS_MISSING", first, version),
        ):
            refused(change, reason, digest=digest, version=stated)


@pytest.mark.requires_live_env
def test_postgresql_inventory_refuses_counts_from_another_installation(intake_blank_db) -> None:
    """The reported digest must belong to the view body that produced the counts."""
    spec = MODEL_SPECS["forecastops"]
    contracts = "model_ready.view_contracts"
    with intake_blank_db.connect() as connection, intake_blank_db.connect() as other:
        client = _PsycopgClient(connection)
        installer = _PsycopgClient(other)
        _install_inventory_relation(client, spec, sleep_seconds=0, installer_sha256="1" * 64)
        client.execute("SET statement_timeout = '45s'")
        installer.execute("SET lock_timeout = '200ms'")
        query_one = client.query_one
        around_stats: dict[str, Any] = {"before": lambda: None, "after": lambda: None}

        def interleaved(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            if spec.relation not in sql:
                return query_one(sql, params)
            around_stats["before"]()
            row = query_one(sql, params)
            around_stats["after"]()
            return row

        client.query_one = interleaved  # type: ignore[method-assign]
        source = PostgresModelReadySource(client)

        for change in (
            f"UPDATE {contracts} SET installer_sha256 = repeat('2', 64)",
            f"UPDATE {contracts} SET training_enabled = FALSE, blocked_reason = 'TEST_DISABLED'",
            f"DELETE FROM {contracts}",
        ):
            _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="1" * 64)
            around_stats["before"] = lambda change=change: installer.execute(change)
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "45s"

        # Once counted, the view cannot be replaced until the contract is reread.
        _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="1" * 64)
        refusals: list[str] = []

        def replace_view() -> None:
            with pytest.raises(Exception, match="lock timeout") as failure:
                _install_inventory_relation(installer, spec, sleep_seconds=0)
            refusals.append(failure.value.sqlstate)

        around_stats.update(before=lambda: None, after=replace_view)
        inventory = source.inventory(spec)
        assert refusals == ["55P03"]
        assert (inventory.installer_sha256, inventory.total_row_count) == ("1" * 64, 1)


@contextmanager
def _inventory_adapter(database: Any, adapter: str) -> Any:
    """One production QueryClient over its own PostgreSQL connection."""
    if adapter == "cli":
        from apps.data_platform.geography_backfill import _QmarkQueryClient

        # The inventory command opens exactly this: no autocommit, no transaction().
        with database.connect(autocommit=False) as connection:
            yield _QmarkQueryClient(connection), connection.rollback
        return
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    with ConnectionPool(
        make_conninfo(**{**database.server.admin_params, "dbname": database.dbname}),
        min_size=1, max_size=1, kwargs={"row_factory": dict_row}, open=True,
    ) as pool:
        yield PostgresEngine(
            "postgresql://isolated@127.0.0.1/isolated",
            pool=pool, bootstrap=False, validate_schema=False,
        ), lambda: None


def _around_stats(monkeypatch, client: Any, spec: Any, *, before: Any = None, after: Any = None) -> None:
    """Run another connection's work next to the one statement that counts rows."""
    query_one = client.query_one

    def interleaved(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        counting = f"FROM {spec.relation} " in sql
        if counting and before:
            before()
        row = query_one(sql, params)
        if counting and after:
            after()
        return row

    monkeypatch.setattr(client, "query_one", interleaved)


def _reinstall(installer: _PsycopgClient, spec: Any, *, copies: int, digest: str) -> None:
    """Replace the view body and its registry row together, as the installer does."""
    body = installer.query_one("SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,))["body"]
    replaced = re.sub(r"generate_series\(1, \d+\)", f"generate_series(1, {copies})", body)
    assert replaced != body
    with installer.transaction():
        installer.execute(f"CREATE OR REPLACE VIEW {spec.relation} AS {replaced}")
        installer.execute(
            "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', TRUE, NULL, NULL) "
            "ON CONFLICT (relation_name) DO UPDATE SET view_version = EXCLUDED.view_version",
            (spec.relation, spec.expected_view_version),
        )
        installer.execute(
            "UPDATE model_ready.view_contracts SET installer_sha256 = ? WHERE relation_name = ?",
            (digest, spec.relation),
        )


def _install_first(installer: _PsycopgClient, spec: Any) -> None:
    _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="1" * 64)
    installer.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS view_contracts_relation "
        "ON model_ready.view_contracts (relation_name)"
    )


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
def test_postgresql_adapters_never_pair_a_digest_with_another_installations_rows(
    intake_blank_db, monkeypatch, adapter: str
) -> None:
    """Same view version, different digest and row count, committed mid-inventory."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        source = PostgresModelReadySource(client)
        first = source.inventory(spec)
        assert (first.installer_sha256, first.total_row_count) == ("1" * 64, 1)
        rollback()

        with monkeypatch.context() as patch:
            _around_stats(
                patch, client, spec,
                before=lambda: _reinstall(installer, spec, copies=3, digest="2" * 64),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
        rollback()
        second = source.inventory(spec)
        assert (second.installer_sha256, second.total_row_count) == ("2" * 64, 3)
        assert _statement_timeout(client) == "0"
        rollback()

        # The refusals that describe the view's shape belong to one installation too.
        installer.execute(f"ALTER VIEW {spec.relation} RENAME COLUMN {spec.label_column} TO renamed")
        shape = "information_schema.columns"
        query = client.query

        def reinstalled_before_shape(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            if shape in sql:
                installer.execute(
                    "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('3', 64)"
                )
            return query(sql, params)

        with monkeypatch.context() as patch:
            patch.setattr(client, "query", reinstalled_before_shape)
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
        rollback()
        missing = source.inventory(spec)
        assert missing.blocked_reason == "MODEL_READY_COLUMNS_MISSING"
        assert missing.installer_sha256 == "3" * 64


@pytest.mark.requires_live_env
def test_postgresql_contract_reread_is_bounded_while_the_registry_is_locked(
    intake_blank_db, monkeypatch
) -> None:
    """Waiting for the registry must not hold the view's lock without a limit.

    Only the pooled engine can wait here: its first registry read was its own
    transaction, whereas the command's still holds that read's lock.
    """
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, "engine") as (engine, _),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        installer.execute("SET lock_timeout = '2s'")
        # Only a reread with no limit of its own ever gets this far.
        watchdog = threading.Timer(10, lambda: third.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        ))

        def lock_registry() -> None:
            other.execute("BEGIN")
            other.execute("LOCK TABLE model_ready.view_contracts IN ACCESS EXCLUSIVE MODE")
            watchdog.start()

        try:
            with monkeypatch.context() as patch:
                _around_stats(patch, engine, spec, after=lock_registry)
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
                    PostgresModelReadySource(engine, inventory_timeout_ms=500).inventory(spec)
        finally:
            watchdog.cancel()
            other.execute("ROLLBACK")

        # The pooled connection carries no leftover limit, transaction or view lock.
        assert _statement_timeout(engine) == "0"
        _reinstall(installer, spec, copies=2, digest="2" * 64)
        after = PostgresModelReadySource(engine).inventory(spec)
        assert (after.installer_sha256, after.total_row_count) == ("2" * 64, 2)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("branch", ("relation_missing", "columns_missing"))
def test_postgresql_missing_branch_contract_reread_is_bounded_while_registry_locked(
    intake_blank_db, monkeypatch, branch: str
) -> None:
    """Both early-refusal contract rereads must be bounded by inventory_timeout_ms."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, "engine") as (engine, _),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        installer.execute("SET lock_timeout = '2s'")
        if branch == "relation_missing":
            installer.execute(f"DROP VIEW {spec.relation}")
            expected_reason = "MODEL_READY_RELATION_MISSING"
        else:
            installer.execute(f"ALTER VIEW {spec.relation} RENAME COLUMN {spec.label_column} TO renamed")
            expected_reason = "MODEL_READY_COLUMNS_MISSING"

        watchdog_fired: list[bool] = []

        def terminate_waiter() -> None:
            watchdog_fired.append(True)
            third.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )

        watchdog = threading.Timer(10, terminate_waiter)
        locked = False

        def lock_registry() -> None:
            nonlocal locked
            if locked:
                return
            locked = True
            other.execute("BEGIN")
            other.execute("LOCK TABLE model_ready.view_contracts IN ACCESS EXCLUSIVE MODE")
            watchdog.start()

        try:
            with monkeypatch.context() as patch:
                if branch == "relation_missing":
                    query_one = engine.query_one

                    def after_missing_relation(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
                        row = query_one(sql, params)
                        if "to_regclass" in sql and params == (spec.relation,):
                            assert row is None or not row.get("relation")
                            lock_registry()
                        return row

                    patch.setattr(engine, "query_one", after_missing_relation)
                else:
                    query = engine.query

                    def after_missing_columns(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
                        rows = query(sql, params)
                        if "information_schema.columns" in sql:
                            lock_registry()
                        return rows

                    patch.setattr(engine, "query", after_missing_columns)

                with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
                    PostgresModelReadySource(engine, inventory_timeout_ms=500).inventory(spec)
        finally:
            watchdog.cancel()
            other.execute("ROLLBACK")

        assert locked
        assert not watchdog_fired
        assert _statement_timeout(engine) == "0"
        refused = PostgresModelReadySource(engine).inventory(spec).to_dict()
        assert refused["blocked_reason"] == expected_reason
        assert refused["installer_sha256"] == "1" * 64
        assert {refused[name] for name in _MEASURED_COUNTS} == {None}
        if branch == "relation_missing":
            _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="2" * 64)
        else:
            installer.execute(f"DROP VIEW {spec.relation}")
            _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="2" * 64)
        recovered = PostgresModelReadySource(engine).inventory(spec)
        assert (recovered.installer_sha256, recovered.total_row_count) == ("2" * 64, 1)


class _Pg8000DatabaseError(Exception):
    """Matches pg8000 1.31.8: SQLSTATE lives in args[0]['C'], with no .sqlstate attr."""


class _Pg8000CursorAdapter:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    @property
    def description(self) -> Any:
        return self._cursor.description

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        try:
            return self._cursor.execute(sql, params)
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate is None:
                raise
            raise _Pg8000DatabaseError({"S": "ERROR", "V": "ERROR", "C": sqlstate, "M": str(exc)}) from None

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()


class _Pg8000ConnectionAdapter:
    def __init__(self, connection: Any) -> None:
        self._conn = connection

    def cursor(self) -> _Pg8000CursorAdapter:
        return _Pg8000CursorAdapter(self._conn.cursor())

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("driver", ("psycopg", "pg8000"))
def test_postgresql_inventory_command_client_is_bounded(intake_blank_db, driver: str) -> None:
    """The command's client has no transaction() and supports both psycopg and pg8000."""
    from apps.data_platform.geography_backfill import _QmarkQueryClient

    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, "cli") as (raw_client, rollback),
    ):
        client = (
            raw_client
            if driver == "psycopg"
            else _QmarkQueryClient(_Pg8000ConnectionAdapter(raw_client._conn))
        )
        installer = _PsycopgClient(other)
        _install_inventory_relation(installer, spec, sleep_seconds=5, installer_sha256="1" * 64)
        bounded = PostgresModelReadySource(client, inventory_timeout_ms=200)
        with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
            bounded.inventory(spec)
        rollback()
        assert _statement_timeout(client) == "0"
        rollback()

        installer.execute("SET lock_timeout = '2s'")
        _install_inventory_relation(installer, spec, sleep_seconds=0, installer_sha256="2" * 64)
        inventory = PostgresModelReadySource(client).inventory(spec)
        assert (inventory.installer_sha256, inventory.total_row_count) == ("2" * 64, 1)
        # Success leaves the command's own open transaction unlimited again.
        assert _statement_timeout(client) == "0"
        rollback()

        if driver == "pg8000":
            body = installer.query_one(
                "SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,)
            )["body"].rstrip("; ")
            installer.execute(
                f"CREATE OR REPLACE VIEW {spec.relation} AS {body} "
                "WHERE 1 / (random() * 0)::integer = 1"
            )
            with pytest.raises(_Pg8000DatabaseError) as failure:
                bounded.inventory(spec)
            assert failure.value.args[0]["C"] == "22012"
            rollback()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE", "READ COMMITTED"))
def test_postgresql_fixed_snapshot_does_not_hide_a_reinstalled_view(
    intake_blank_db, adapter: str, isolation: str
) -> None:
    """A read-only caller's old registry row cannot vouch for the view as it is now."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        with reader():
            unchanged = source.inventory(spec)
            assert (unchanged.installer_sha256, unchanged.total_row_count) == ("1" * 64, 1)

        # A rolled-back update stamps xmax on the registry row without changing the contract.
        with other.transaction(force_rollback=True):
            installer.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = ? WHERE relation_name = ?",
                ("9" * 64, spec.relation),
            )
        with reader():
            after_rollback = source.inventory(spec)
            assert (after_rollback.installer_sha256, after_rollback.total_row_count) == ("1" * 64, 1)

        with reader():
            with other.transaction(force_rollback=True):
                installer.execute(
                    "UPDATE model_ready.view_contracts SET installer_sha256 = ? WHERE relation_name = ?",
                    ("8" * 64, spec.relation),
                )
            during_rollback = source.inventory(spec)
            assert (during_rollback.installer_sha256, during_rollback.total_row_count) == ("1" * 64, 1)

        with reader():
            _reinstall(installer, spec, copies=3, digest="2" * 64)
            if isolation == "READ COMMITTED":
                current = source.inventory(spec)
                assert (current.installer_sha256, current.total_row_count) == ("2" * 64, 3)
            else:
                # The registry still answers with the first digest here, while the
                # view already counts the second installation's rows.
                assert client.query_one(
                    "SELECT installer_sha256 FROM model_ready.view_contracts"
                ) == {"installer_sha256": "1" * 64}
                assert client.query_one(f"SELECT count(*) AS n FROM {spec.relation}") == {"n": 3}
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)

        # A snapshot taken after the reinstallation is complete and current.
        with reader():
            current = source.inventory(spec)
            assert (current.installer_sha256, current.total_row_count) == ("2" * 64, 3)


@pytest.mark.requires_live_env
def test_postgresql_rolled_back_installer_does_not_mark_intact_contract_superseded(
    intake_blank_db, tmp_path: Path
) -> None:
    """A real installer rollback after updating view_contracts must not break read-only snapshots."""
    from product_ops.modeling.install_views import ModelReadyViewInstallError

    spec = MODEL_SPECS["forecastops"]
    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        client = _PsycopgClient(
            connection,
            verification_connection_factory=lambda timeout_ms: intake_blank_db.connect(
                autocommit=False,
                connect_timeout=max(1, (int(timeout_ms) + 999) // 1000),
            ),
        )
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)
        baseline = source.inventory(spec)

        sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
        target = (
            "'model_ready.candidate_site_view',\n"
            "        'candidate_site_view',\n"
            "        'candidate-site-view-v2',"
        )
        start = sql.index(target)
        active_block = "'ACTIVE',\n        TRUE,\n        NULL,"
        active_at = sql.index(active_block, start)
        broken_sql = (
            sql[:active_at]
            + "'BLOCKED',\n        FALSE,\n        'TEST_POST_UPDATE_ROLLBACK',"
            + sql[active_at + len(active_block) :]
        )
        broken_sql_path = tmp_path / "broken_model_ready_views.sql"
        broken_sql_path.write_text(broken_sql, encoding="utf-8")

        with pytest.raises(ModelReadyViewInstallError, match="candidate_site_view: not ACTIVE"):
            ModelReadyViewInstaller(client, sql_path=broken_sql_path).install()

        # The aborted installer transaction really left xmax stamped on the intact row.
        stamped = client.query_one(
            "SELECT xmin::text, xmax::text, xmax::text NOT IN ('0', xmin::text) AS has_xmax "
            "FROM model_ready.view_contracts WHERE relation_name = ?",
            (spec.relation,),
        )
        assert stamped is not None and stamped["has_xmax"] is True

        for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            with connection.transaction():
                connection.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                assert source.inventory(spec) == baseline


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE", "READ COMMITTED"))
def test_postgresql_fixed_snapshot_catches_savepoint_reinstall_and_upstream_view_change(
    intake_blank_db, adapter: str, isolation: str
) -> None:
    """Subtransaction reinstalls and upstream view replacements cannot bypass fixed snapshots."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        installer.execute("CREATE TABLE model_ready.xid_advance (n int)")
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        body = installer.query_one("SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,))["body"]
        replaced = re.sub(r"generate_series\(1, \d+\)", "generate_series(1, 3)", body)
        assert replaced != body

        # Reinstall A -> B inside a savepoint, let a third connection commit a
        # newer top-level XID, take the reader snapshot, then commit the outer
        # transaction. The old row's xmax is a subxid below snap_xmax.
        other_open = False
        try:
            other.execute("BEGIN")
            other_open = True
            other.execute("INSERT INTO model_ready.xid_advance VALUES (1)")
            other.execute("SAVEPOINT reinstall_sp")
            other.execute(f"CREATE OR REPLACE VIEW {spec.relation} AS {replaced}")
            other.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = %s "
                "WHERE relation_name = %s",
                ("2" * 64, spec.relation),
            )
            other.execute("RELEASE SAVEPOINT reinstall_sp")
            third.execute("INSERT INTO model_ready.xid_advance VALUES (2)")

            with reader():
                other.execute("COMMIT")
                other_open = False
                if isolation == "READ COMMITTED":
                    current = source.inventory(spec)
                    assert (current.installer_sha256, current.total_row_count) == ("2" * 64, 3)
                else:
                    probe = client.query_one(
                        "SELECT c.xmax::text AS raw_xmax, "
                        "pg_visible_in_snapshot(c.xmax::text::xid8, pg_current_snapshot()) "
                        "AS visible_in_snapshot "
                        "FROM model_ready.view_contracts AS c WHERE c.relation_name = ?",
                        (spec.relation,),
                    )
                    assert probe is not None
                    assert probe["raw_xmax"] != "0"
                    assert probe["visible_in_snapshot"] is True
                    with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                        source.inventory(spec)
        finally:
            if other_open:
                other.execute("ROLLBACK")

        assert _statement_timeout(client) == "0"
        rollback()

        with reader():
            after_commit = source.inventory(spec)
            assert (after_commit.installer_sha256, after_commit.total_row_count) == ("2" * 64, 3)

        if isolation in ("REPEATABLE READ", "SERIALIZABLE"):
            # A rolled-back savepoint inside a committed outer transaction must
            # not mark an intact contract superseded.
            aborted_body = re.sub(r"generate_series\(1, \d+\)", "generate_series(1, 5)", replaced)
            assert aborted_body != replaced
            other.execute("BEGIN")
            other.execute("INSERT INTO model_ready.xid_advance VALUES (3)")
            other.execute("SAVEPOINT aborted_sp")
            other.execute(f"CREATE OR REPLACE VIEW {spec.relation} AS {aborted_body}")
            other.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = %s "
                "WHERE relation_name = %s",
                ("9" * 64, spec.relation),
            )
            other.execute("ROLLBACK TO SAVEPOINT aborted_sp")
            other.execute("COMMIT")
            with reader():
                intact = source.inventory(spec)
                assert (intact.installer_sha256, intact.total_row_count) == ("2" * 64, 3)

            # Replacing an upstream view referenced by spec.relation after the
            # snapshot starts must also be refused.
            installer.execute("CREATE VIEW model_ready.helper_src AS SELECT 1 AS n")
            helper_body = re.sub(
                r"generate_series\(1, \d+\)",
                "generate_series(1, (SELECT n FROM model_ready.helper_src))",
                replaced,
            )
            assert helper_body != replaced
            with installer.transaction():
                installer.execute(f"CREATE OR REPLACE VIEW {spec.relation} AS {helper_body}")
                installer.execute(
                    "UPDATE model_ready.view_contracts SET installer_sha256 = ? "
                    "WHERE relation_name = ?",
                    ("3" * 64, spec.relation),
                )
            with reader():
                installer.execute("CREATE OR REPLACE VIEW model_ready.helper_src AS SELECT 4 AS n")
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
            assert _statement_timeout(client) == "0"
            rollback()
            with reader():
                refreshed = source.inventory(spec)
                assert (refreshed.installer_sha256, refreshed.total_row_count) == ("3" * 64, 4)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE"))
def test_postgresql_fixed_snapshot_allows_committed_row_locks_on_view_contracts(
    intake_blank_db, adapter: str, isolation: str
) -> None:
    """Committed SELECT FOR UPDATE / FOR SHARE locks on view_contracts do not supersede a view."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        with reader():
            other.execute("BEGIN")
            other.execute(
                "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR UPDATE",
                (spec.relation,),
            )
            other.execute("COMMIT")
            stamped = client.query_one(
                "SELECT xmin::text, xmax::text, xmax::text NOT IN ('0', xmin::text) AS has_xmax "
                "FROM model_ready.view_contracts WHERE relation_name = ?",
                (spec.relation,),
            )
            assert stamped is not None and stamped["has_xmax"] is True
            after_for_update = source.inventory(spec)
            assert (after_for_update.installer_sha256, after_for_update.total_row_count) == (
                "1" * 64,
                1,
            )

        with reader():
            other.execute("BEGIN")
            third.execute("BEGIN")
            other.execute(
                "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR SHARE",
                (spec.relation,),
            )
            third.execute(
                "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR SHARE",
                (spec.relation,),
            )
            other.execute("COMMIT")
            third.execute("COMMIT")
            after_for_share = source.inventory(spec)
            assert (after_for_share.installer_sha256, after_for_share.total_row_count) == (
                "1" * 64,
                1,
            )

        for lock_clause in ("FOR SHARE", "FOR KEY SHARE", "FOR NO KEY UPDATE"):
            with reader():
                other.execute("BEGIN")
                try:
                    other.execute(
                        f"SELECT * FROM model_ready.view_contracts WHERE relation_name = %s {lock_clause}",
                        (spec.relation,),
                    )
                    other.execute("COMMIT")
                except Exception:
                    other.execute("ROLLBACK")
                    raise
                after_single_lock = source.inventory(spec)
                assert (after_single_lock.installer_sha256, after_single_lock.total_row_count) == (
                    "1" * 64,
                    1,
                )
                assert _statement_timeout(client) == "0"

        # A held (then rolled-back) row lock also must not trigger a false refusal.
        for lock_clause in ("FOR KEY SHARE", "FOR NO KEY UPDATE"):
            with reader():
                other.execute("BEGIN")
                try:
                    other.execute(
                        f"SELECT * FROM model_ready.view_contracts WHERE relation_name = %s {lock_clause}",
                        (spec.relation,),
                    )
                    held_lock_ok = source.inventory(spec)
                    assert (held_lock_ok.installer_sha256, held_lock_ok.total_row_count) == (
                        "1" * 64,
                        1,
                    )
                    assert _statement_timeout(client) == "0"
                finally:
                    other.execute("ROLLBACK")


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE"))
def test_postgresql_fixed_snapshot_refuses_committed_registry_only_updates(
    intake_blank_db, adapter: str, isolation: str
) -> None:
    """Committed registry-only UPDATEs without view DDL are refused in fixed snapshots."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        installer.execute("CREATE TABLE model_ready.xid_advance (n int)")
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        # 1) Committed disable without view DDL.
        with reader():
            installer.execute(
                "UPDATE model_ready.view_contracts "
                "SET training_enabled = FALSE, blocked_reason = 'TEST_DISABLED' "
                "WHERE relation_name = ?",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"
        with reader():
            disabled = source.inventory(spec)
            assert disabled.blocked_reason == "TEST_DISABLED"
            assert disabled.contract_trainable is False
            assert disabled.total_row_count is None

        # Restore active contract with digest 1*64 for the remaining cases.
        _install_first(installer, spec)

        # 2) Committed digest change without view DDL.
        with reader():
            installer.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('2', 64) "
                "WHERE relation_name = ?",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"
        with reader():
            updated = source.inventory(spec)
            assert (updated.installer_sha256, updated.total_row_count) == ("2" * 64, 1)

        # 3) Committed savepoint UPDATE (subxid < snap_xmax) without view DDL.
        other_open = False
        try:
            other.execute("BEGIN")
            other_open = True
            other.execute("INSERT INTO model_ready.xid_advance VALUES (1)")
            other.execute("SAVEPOINT sp_upd")
            other.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('3', 64) "
                "WHERE relation_name = %s",
                (spec.relation,),
            )
            other.execute("RELEASE SAVEPOINT sp_upd")
            third.execute("INSERT INTO model_ready.xid_advance VALUES (2)")
            with reader():
                other.execute("COMMIT")
                other_open = False
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
                assert _statement_timeout(client) == "0"
        finally:
            if other_open:
                other.execute("ROLLBACK")
        with reader():
            after_sp = source.inventory(spec)
            assert (after_sp.installer_sha256, after_sp.total_row_count) == ("3" * 64, 1)

        # 4) Rolled-back savepoint UPDATE inside a committed outer tx stays accepted.
        other_open = False
        try:
            with reader():
                other.execute("BEGIN")
                other_open = True
                other.execute("INSERT INTO model_ready.xid_advance VALUES (3)")
                other.execute("SAVEPOINT aborted_sp_upd")
                other.execute(
                    "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('9', 64) "
                    "WHERE relation_name = %s",
                    (spec.relation,),
                )
                other.execute("ROLLBACK TO SAVEPOINT aborted_sp_upd")
                other.execute("COMMIT")
                other_open = False
                intact = source.inventory(spec)
                assert (intact.installer_sha256, intact.total_row_count) == ("3" * 64, 1)
                assert _statement_timeout(client) == "0"
        finally:
            if other_open:
                other.execute("ROLLBACK")

        # 5) MultiXact FOR KEY SHARE + concurrent non-key UPDATE committed mid-snapshot.
        other_open = False
        third_open = False
        try:
            with reader():
                third.execute("BEGIN")
                third_open = True
                third.execute(
                    "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR KEY SHARE",
                    (spec.relation,),
                )
                other.execute("BEGIN")
                other_open = True
                other.execute(
                    "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('4', 64) "
                    "WHERE relation_name = %s",
                    (spec.relation,),
                )
                third.execute("COMMIT")
                third_open = False
                other.execute("COMMIT")
                other_open = False
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
                assert _statement_timeout(client) == "0"
        finally:
            if other_open:
                other.execute("ROLLBACK")
            if third_open:
                third.execute("ROLLBACK")
        with reader():
            after_multixact = source.inventory(spec)
            assert (after_multixact.installer_sha256, after_multixact.total_row_count) == (
                "4" * 64,
                1,
            )

        # 6) A -> B -> A registry-only UPDATE committed mid-snapshot.
        with reader():
            installer.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('5', 64) "
                "WHERE relation_name = ?",
                (spec.relation,),
            )
            installer.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('4', 64) "
                "WHERE relation_name = ?",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"
        with reader():
            after_aba = source.inventory(spec)
            assert (after_aba.installer_sha256, after_aba.total_row_count) == ("4" * 64, 1)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE"))
def test_postgresql_fixed_snapshot_refuses_committed_registry_only_deletes(
    intake_blank_db, monkeypatch, adapter: str, isolation: str
) -> None:
    """Committed registry-only DELETEs (before/after count, savepoint, MultiXact, A->0->A) fail closed."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        intake_blank_db.connect() as third,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        installer.execute("CREATE TABLE model_ready.xid_advance (n int)")
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        # 1) Committed DELETE before counting.
        with reader():
            installer.execute(
                "DELETE FROM model_ready.view_contracts WHERE relation_name = ?",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"
        with reader():
            missing_reg = source.inventory(spec).to_dict()
            assert missing_reg["blocked_reason"] == "MODEL_READY_CONTRACT_NOT_REGISTERED"
            assert missing_reg["installer_sha256"] is None
            assert missing_reg["contract_version"] is None
            assert {missing_reg[name] for name in _MEASURED_COUNTS} == {None}

        # 2) Committed DELETE after counting (same-snapshot stats already ran).
        _install_first(installer, spec)
        with reader():
            with monkeypatch.context() as patch:
                _around_stats(
                    patch,
                    client,
                    spec,
                    after=lambda: installer.execute(
                        "DELETE FROM model_ready.view_contracts WHERE relation_name = ?",
                        (spec.relation,),
                    ),
                )
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
            assert _statement_timeout(client) == "0"

        # 3) Committed savepoint DELETE (subxid < snap_xmax).
        _install_first(installer, spec)
        other_open = False
        try:
            other.execute("BEGIN")
            other_open = True
            other.execute("INSERT INTO model_ready.xid_advance VALUES (1)")
            other.execute("SAVEPOINT sp_del")
            other.execute(
                "DELETE FROM model_ready.view_contracts WHERE relation_name = %s",
                (spec.relation,),
            )
            other.execute("RELEASE SAVEPOINT sp_del")
            third.execute("INSERT INTO model_ready.xid_advance VALUES (2)")
            with reader():
                other.execute("COMMIT")
                other_open = False
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
                assert _statement_timeout(client) == "0"
        finally:
            if other_open:
                other.execute("ROLLBACK")

        # 4) Rolled-back DELETE and rolled-back savepoint DELETE stay accepted.
        _install_first(installer, spec)
        with reader():
            with other.transaction(force_rollback=True):
                installer.execute(
                    "DELETE FROM model_ready.view_contracts WHERE relation_name = ?",
                    (spec.relation,),
                )
            intact_rb = source.inventory(spec)
            assert (intact_rb.installer_sha256, intact_rb.total_row_count) == ("1" * 64, 1)

        with reader():
            other.execute("BEGIN")
            try:
                other.execute("INSERT INTO model_ready.xid_advance VALUES (3)")
                other.execute("SAVEPOINT aborted_sp_del")
                other.execute(
                    "DELETE FROM model_ready.view_contracts WHERE relation_name = %s",
                    (spec.relation,),
                )
                other.execute("ROLLBACK TO SAVEPOINT aborted_sp_del")
                other.execute("COMMIT")
            except Exception:
                other.execute("ROLLBACK")
                raise
            intact_sp = source.inventory(spec)
            assert (intact_sp.installer_sha256, intact_sp.total_row_count) == ("1" * 64, 1)

        # 5) MultiXact FOR KEY SHARE + DELETE committed mid-snapshot.
        other_open = False
        third_open = False
        try:
            with reader():
                third.execute("BEGIN")
                third_open = True
                third.execute(
                    "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR KEY SHARE",
                    (spec.relation,),
                )
                other.execute("BEGIN")
                other_open = True
                other.execute(
                    "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR KEY SHARE",
                    (spec.relation,),
                )
                third.execute("COMMIT")
                third_open = False
                other.execute(
                    "DELETE FROM model_ready.view_contracts WHERE relation_name = %s",
                    (spec.relation,),
                )
                other.execute("COMMIT")
                other_open = False
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
                assert _statement_timeout(client) == "0"
        finally:
            if other_open:
                other.execute("ROLLBACK")
            if third_open:
                third.execute("ROLLBACK")

        # 6) DELETE + re-INSERT (A -> empty -> A) committed mid-snapshot.
        _install_first(installer, spec)
        with reader():
            with installer.transaction():
                installer.execute(
                    "DELETE FROM model_ready.view_contracts WHERE relation_name = ?",
                    (spec.relation,),
                )
                installer.execute(
                    "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', TRUE, NULL, ?)",
                    (spec.relation, spec.expected_view_version, "1" * 64),
                )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"
        with reader():
            after_reinsert = source.inventory(spec)
            assert (after_reinsert.installer_sha256, after_reinsert.total_row_count) == (
                "1" * 64,
                1,
            )


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("isolation", ("REPEATABLE READ", "SERIALIZABLE"))
@pytest.mark.parametrize("branch", ("relation_missing", "columns_missing"))
def test_postgresql_fixed_snapshot_missing_branches_verify_registry(
    intake_blank_db, adapter: str, isolation: str, branch: str
) -> None:
    """Early-return missing branches retain null/digest semantics and refuse mid-snapshot deletes."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        if branch == "relation_missing":
            installer.execute(f"DROP VIEW {spec.relation}")
            expected_reason = "MODEL_READY_RELATION_MISSING"
        else:
            installer.execute(
                f"ALTER VIEW {spec.relation} RENAME COLUMN {spec.label_column} TO renamed_label"
            )
            expected_reason = "MODEL_READY_COLUMNS_MISSING"
        source = PostgresModelReadySource(client)
        execute = client.execute if adapter == "engine" else client._conn.execute

        @contextmanager
        def reader() -> Any:
            with client.transaction() if adapter == "engine" else nullcontext():
                execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                try:
                    yield
                finally:
                    rollback()

        # Unchanged registry: returns refusal with preserved digest/version and null counts.
        with reader():
            item = source.inventory(spec).to_dict()
            assert item["blocked_reason"] == expected_reason
            assert item["installer_sha256"] == "1" * 64
            assert item["contract_version"] == spec.expected_view_version
            assert item["temporal_min"] is item["temporal_max"] is None
            assert {item[name] for name in _MEASURED_COUNTS} == {None}
            assert item["ready"] is False
            assert _statement_timeout(client) == "0"

        # Registry deleted mid-snapshot: refused instead of returning stale refusal.
        with reader():
            installer.execute(
                "DELETE FROM model_ready.view_contracts WHERE relation_name = ?",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            assert _statement_timeout(client) == "0"


@pytest.mark.requires_live_env
def test_postgresql_fixed_snapshot_verification_security_boundaries(
    intake_blank_db, intake_pg_server, monkeypatch
) -> None:
    """Unknown sources, origin/role/tenant mismatches, and timeouts all fail closed."""
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from apps.data_platform.geography_backfill import _QmarkQueryClient
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    spec = MODEL_SPECS["forecastops"]
    other_db_name = intake_pg_server.create_database()
    role_a = f"odp_ver_a_{uuid5(_PG_NAMESPACE, intake_blank_db.dbname).hex[:8]}"
    role_b = f"odp_ver_b_{uuid5(_PG_NAMESPACE, intake_blank_db.dbname).hex[:8]}"
    tenant_role = f"odp_ver_t_{uuid5(_PG_NAMESPACE, intake_blank_db.dbname).hex[:8]}"
    role_pw = f"ver_{uuid5(_PG_NAMESPACE, intake_blank_db.dbname).hex[:16]}"
    tenant_a = str(_uuid("tenant:verify-a"))
    tenant_b = str(_uuid("tenant:verify-b"))
    try:
        with intake_blank_db.connect() as admin:
            _install_first(_PsycopgClient(admin), spec)
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role_a), sql.Literal(role_pw)
                )
            )
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role_b), sql.Literal(role_pw)
                )
            )
            admin.execute(
                sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(tenant_role))
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(tenant_role), sql.Identifier(role_a)
                )
            )
            admin.execute(
                sql.SQL("GRANT USAGE ON SCHEMA model_ready TO {}, {}, {}").format(
                    sql.Identifier(role_a),
                    sql.Identifier(role_b),
                    sql.Identifier(tenant_role),
                )
            )
            admin.execute(
                sql.SQL("GRANT SELECT ON model_ready.view_contracts, {} TO {}, {}, {}").format(
                    sql.Identifier(*spec.relation.split(".")),
                    sql.Identifier(role_a),
                    sql.Identifier(role_b),
                    sql.Identifier(tenant_role),
                )
            )

        # 1) Unknown / unconfigured sources fail closed (never guess from URL).
        class _CustomFakePool:
            def __init__(self, conn: Any) -> None:
                self._conn = conn

            @contextmanager
            def connection(self):
                yield self._conn

            def close(self) -> None:
                pass

        with intake_blank_db.connect(autocommit=False, row_factory=dict_row) as raw_conn:
            fake_engine = PostgresEngine(
                intake_blank_db.url(),
                pool=_CustomFakePool(raw_conn),
                bootstrap=False,
                validate_schema=False,
            )
            with fake_engine.transaction():
                fake_engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                with pytest.raises(
                    ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE"
                ):
                    PostgresModelReadySource(fake_engine).inventory(spec)
            raw_conn.rollback()

        with intake_blank_db.connect(autocommit=False) as raw_conn:
            unconfigured_pg8000_cli = _QmarkQueryClient(_Pg8000ConnectionAdapter(raw_conn))
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            with pytest.raises(
                ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE"
            ):
                PostgresModelReadySource(unconfigured_pg8000_cli).inventory(spec)
            raw_conn.rollback()

            unconfigured_psy = _PsycopgClient(raw_conn)
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            with pytest.raises(
                ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE"
            ):
                PostgresModelReadySource(unconfigured_psy).inventory(spec)
            raw_conn.rollback()

        # 2) Origin mismatch: different database on the same server.
        with intake_blank_db.connect(autocommit=False) as raw_conn:
            wrong_db_client = _PsycopgClient(
                raw_conn,
                verification_connection_factory=lambda _ms: intake_pg_server.connect(
                    other_db_name, autocommit=False
                ),
            )
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            with pytest.raises(
                ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_ORIGIN_MISMATCH"
            ):
                PostgresModelReadySource(wrong_db_client).inventory(spec)
            raw_conn.rollback()

        # 3) Origin mismatch: different login role (session_user).
        with intake_blank_db.connect(autocommit=False, user=role_a, password=role_pw) as raw_conn:
            wrong_role_client = _PsycopgClient(
                raw_conn,
                verification_connection_factory=lambda _ms: intake_blank_db.connect(
                    autocommit=False, user=role_b, password=role_pw
                ),
            )
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            with pytest.raises(
                ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_ORIGIN_MISMATCH"
            ):
                PostgresModelReadySource(wrong_role_client).inventory(spec)
            raw_conn.rollback()

        # 4) Same role + tenant RLS enforcement without privilege elevation.
        with intake_blank_db.connect() as admin:
            admin.execute(
                "ALTER TABLE model_ready.view_contracts ADD COLUMN IF NOT EXISTS tenant_id uuid"
            )
            admin.execute(
                "UPDATE model_ready.view_contracts SET tenant_id = %s", (tenant_a,)
            )
            admin.execute("ALTER TABLE model_ready.view_contracts ENABLE ROW LEVEL SECURITY")
            admin.execute("ALTER TABLE model_ready.view_contracts FORCE ROW LEVEL SECURITY")
            admin.execute(
                "CREATE POLICY vc_tenant_isolation ON model_ready.view_contracts "
                "USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)"
            )

        with intake_blank_db.connect(autocommit=False, user=role_a, password=role_pw) as raw_conn:
            assert raw_conn.info.password == role_pw
            tenant_client = _PsycopgClient(
                raw_conn,
                verification_connection_factory=lambda _ms: intake_blank_db.connect(
                    autocommit=False, user=role_a, password=role_pw
                ),
            )
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            raw_conn.execute(f"SET LOCAL ROLE {tenant_role}")
            raw_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_a,))
            ok_rls = PostgresModelReadySource(tenant_client).inventory(spec)
            assert (ok_rls.installer_sha256, ok_rls.total_row_count) == ("1" * 64, 1)
            raw_conn.rollback()

            # Unmodified _QmarkQueryClient preserves password auth and tenant RLS on verification.
            cli_rls_client = _QmarkQueryClient(raw_conn)
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            raw_conn.execute(f"SET LOCAL ROLE {tenant_role}")
            raw_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_a,))
            ok_cli_rls = PostgresModelReadySource(cli_rls_client).inventory(spec)
            assert (ok_cli_rls.installer_sha256, ok_cli_rls.total_row_count) == ("1" * 64, 1)
            raw_conn.rollback()

            # Tenant changed concurrently -> refused (caller's fixed snapshot sees tenant_a).
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            raw_conn.execute(f"SET LOCAL ROLE {tenant_role}")
            raw_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_a,))
            assert raw_conn.execute(
                "SELECT relation_name FROM model_ready.view_contracts"
            ).fetchall()
            with intake_blank_db.connect() as admin:
                admin.execute(
                    "UPDATE model_ready.view_contracts SET tenant_id = %s", (tenant_b,)
                )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                PostgresModelReadySource(tenant_client).inventory(spec)
            raw_conn.rollback()

            # Restore tenant_a and confirm unmodified _QmarkQueryClient also refuses concurrent shift.
            with intake_blank_db.connect() as admin:
                admin.execute(
                    "UPDATE model_ready.view_contracts SET tenant_id = %s", (tenant_a,)
                )
            raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            raw_conn.execute(f"SET LOCAL ROLE {tenant_role}")
            raw_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_a,))
            assert raw_conn.execute(
                "SELECT relation_name FROM model_ready.view_contracts"
            ).fetchall()
            with intake_blank_db.connect() as admin:
                admin.execute(
                    "UPDATE model_ready.view_contracts SET tenant_id = %s", (tenant_b,)
                )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                PostgresModelReadySource(cli_rls_client).inventory(spec)
            raw_conn.rollback()

        # Restore table without RLS for timeout test.
        with intake_blank_db.connect() as admin:
            admin.execute("DROP POLICY vc_tenant_isolation ON model_ready.view_contracts")
            admin.execute("ALTER TABLE model_ready.view_contracts NO FORCE ROW LEVEL SECURITY")
            admin.execute("ALTER TABLE model_ready.view_contracts DISABLE ROW LEVEL SECURITY")
            admin.execute("ALTER TABLE model_ready.view_contracts DROP COLUMN tenant_id")
            admin.execute(
                "UPDATE model_ready.view_contracts SET installer_sha256 = repeat('1', 64)"
            )

        # 5) Single-slot PostgresEngine verification timeout leaves pool reusable.
        with (
            intake_blank_db.connect() as locker,
            intake_blank_db.connect() as killer,
            ConnectionPool(
                make_conninfo(
                    **{**intake_pg_server.admin_params, "dbname": intake_blank_db.dbname}
                ),
                min_size=1,
                max_size=1,
                kwargs={"row_factory": dict_row},
                open=True,
            ) as pool,
        ):
            engine = PostgresEngine(
                "postgresql://isolated@127.0.0.1/isolated",
                pool=pool,
                bootstrap=False,
                validate_schema=False,
            )
            import time

            watchdog_fired: list[bool] = []
            watchdog = threading.Timer(
                10,
                lambda: (
                    watchdog_fired.append(True),
                    killer.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    ),
                ),
            )
            locker_thread: list[threading.Thread] = []
            locked = [False]

            def _hold_exclusive_lock() -> None:
                try:
                    locker.execute("SET lock_timeout = '10s'")
                    locker.execute("BEGIN")
                    locker.execute(
                        "LOCK TABLE model_ready.view_contracts IN ACCESS EXCLUSIVE MODE"
                    )
                except Exception:
                    pass
                finally:
                    try:
                        locker.execute("ROLLBACK")
                    except Exception:
                        pass

            def lock_registry() -> None:
                if locked[0]:
                    return
                locked[0] = True
                thread = threading.Thread(target=_hold_exclusive_lock, daemon=True)
                locker_thread.append(thread)
                thread.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    row = killer.execute(
                        "SELECT 1 FROM pg_locks "
                        "WHERE relation = 'model_ready.view_contracts'::regclass "
                        "AND mode = 'AccessExclusiveLock' AND NOT granted"
                    ).fetchone()
                    if row is not None:
                        break
                    time.sleep(0.01)
                watchdog.start()

            try:
                with engine.transaction():
                    engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    with monkeypatch.context() as patch:
                        _around_stats(patch, engine, spec, after=lock_registry)
                        with pytest.raises(
                            ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"
                        ):
                            PostgresModelReadySource(
                                engine, inventory_timeout_ms=500
                            ).inventory(spec)
                    assert _statement_timeout(engine) == "0"
            finally:
                watchdog.cancel()
                for thread in locker_thread:
                    thread.join(timeout=5)
            assert locked[0]
            assert not watchdog_fired
            after = PostgresModelReadySource(engine).inventory(spec)
            assert (after.installer_sha256, after.total_row_count) == ("1" * 64, 1)

        # 6) Connect timeout does not leak credentials in error message.
        import socket

        secret_pw = "super-secret-verify-pw"
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.bind(("127.0.0.1", 0))
        server_sock.listen(1)
        port = server_sock.getsockname()[1]
        try:
            with intake_blank_db.connect(autocommit=False) as raw_conn:
                hanging_client = _PsycopgClient(
                    raw_conn,
                    verification_connection_factory=lambda ms: intake_pg_server.psycopg.connect(
                        f"postgresql://u:{secret_pw}@127.0.0.1:{port}/silent_db",
                        connect_timeout=max(1, (int(ms) + 999) // 1000),
                    ),
                )
                raw_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                with pytest.raises(
                    ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"
                ) as exc_info:
                    PostgresModelReadySource(hanging_client, inventory_timeout_ms=1000).inventory(
                        spec
                    )
                assert secret_pw not in str(exc_info.value)
                assert "silent_db" not in str(exc_info.value)
                raw_conn.rollback()
        finally:
            server_sock.close()
    finally:
        intake_pg_server.drop_database(other_db_name)
        with intake_blank_db.connect() as admin:
            for role in (role_a, role_b, tenant_role):
                admin.execute(f"DROP OWNED BY {role}")
            for role in (role_a, role_b, tenant_role):
                admin.execute(f"DROP ROLE IF EXISTS {role}")


@pytest.mark.requires_live_env
def test_postgresql_cli_inventory_entrypoint_and_pg8000_fixed_snapshot(
    intake_blank_db, monkeypatch, capsys
) -> None:
    """Real geography_backfill.main(['inventory']) and pg8000 fixed-snapshot verification."""
    from apps.data_platform import geography_backfill
    from apps.data_platform.geography_backfill import _QmarkQueryClient

    spec = MODEL_SPECS["forecastops"]
    with intake_blank_db.connect() as admin:
        _install_first(_PsycopgClient(admin), spec)

    monkeypatch.setenv("ODAY_POSTGRES_DSN", intake_blank_db.url())
    # Real _validate_dsn still refuses local/socket DSNs without Cloud SQL.
    assert geography_backfill.main(["inventory", "--model", "forecastops"]) == 2
    assert "approved managed instance" in capsys.readouterr().err

    # Allow only the isolated test socket inside this test to exercise real main() -> _open_connection().
    opened_connections: list[Any] = []
    real_open = geography_backfill._open_connection
    captured_sources: list[Any] = []
    real_source_cls = PostgresModelReadySource

    def recording_open(env: Any) -> Any:
        conn = real_open(env)
        opened_connections.append(conn)
        return conn

    def capturing_source(client: Any, **kwargs: Any) -> Any:
        captured_sources.append(client)
        return real_source_cls(client, **kwargs)

    class _VerifyingPg8000Client(_QmarkQueryClient):
        def __init__(self, connection: Any, *, verification_connection_factory: Any) -> None:
            super().__init__(connection)
            self._verification_connection_factory = verification_connection_factory

        @contextmanager
        def open_readonly_verification_client(self, *, timeout_ms: int):
            if timeout_ms <= 0:
                raise ValueError("timeout_ms must be positive")
            conn = self._verification_connection_factory(timeout_ms)
            try:
                cursor = conn.cursor()
                try:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
                finally:
                    close_cursor = getattr(cursor, "close", None)
                    if callable(close_cursor):
                        close_cursor()
                yield _QmarkQueryClient(conn)
            finally:
                try:
                    conn.rollback()
                except Exception:
                    pass
                conn.close()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                geography_backfill,
                "_validate_dsn",
                lambda _dsn: {
                    "user": None,
                    "password": None,
                    "database": intake_blank_db.dbname,
                    "host": None,
                    "port": None,
                    "cloud_sql_instance": None,
                },
            )
            patch.setattr(geography_backfill, "_open_connection", recording_open)
            import models.model_ready.storage as storage_mod

            patch.setattr(storage_mod, "PostgresModelReadySource", capturing_source)
            exit_code = geography_backfill.main(["inventory", "--model", "forecastops"])
            assert exit_code == 0
            payload = json.loads(capsys.readouterr().out)
            assert payload["installer_sha256"] == "1" * 64
            assert payload["contract_version"] == spec.expected_view_version
            assert [payload[name] for name in _MEASURED_COUNTS] == [1, 0, 0, 0, 0]
            assert len(opened_connections) == 1
            assert isinstance(captured_sources[0], _QmarkQueryClient)

            # Unmodified CLI also succeeds when the database defaults to REPEATABLE READ.
            from psycopg import sql

            with intake_blank_db.connect() as admin:
                admin.execute(
                    sql.SQL(
                        "ALTER DATABASE {} SET default_transaction_isolation = 'repeatable read'"
                    ).format(sql.Identifier(intake_blank_db.dbname))
                )
            try:
                exit_code_rr = geography_backfill.main(["inventory", "--model", "forecastops"])
                assert exit_code_rr == 0
                payload_rr = json.loads(capsys.readouterr().out)
                assert payload_rr["installer_sha256"] == "1" * 64
                assert payload_rr["contract_version"] == spec.expected_view_version
                assert [payload_rr[name] for name in _MEASURED_COUNTS] == [1, 0, 0, 0, 0]
                assert len(opened_connections) == 2
            finally:
                with intake_blank_db.connect() as admin:
                    admin.execute(
                        sql.SQL("ALTER DATABASE {} RESET default_transaction_isolation").format(
                            sql.Identifier(intake_blank_db.dbname)
                        )
                    )

            # Unmodified _QmarkQueryClient in REPEATABLE READ, READ ONLY passes pure locks
            # and refuses committed DELETE via storage-side same-origin verification.
            with (
                intake_blank_db.connect() as other,
                intake_blank_db.connect(autocommit=False) as cli_conn,
            ):
                cli_client = _QmarkQueryClient(cli_conn)
                cli_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cli_client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                other.execute("BEGIN")
                other.execute(
                    "SELECT * FROM model_ready.view_contracts WHERE relation_name = %s FOR UPDATE",
                    (spec.relation,),
                )
                other.execute("COMMIT")
                checked = real_source_cls(cli_client, inventory_timeout_ms=2000).inventory(spec)
                assert (checked.installer_sha256, checked.total_row_count) == ("1" * 64, 1)
                cli_conn.rollback()

                cli_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cli_client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                other.execute(
                    "DELETE FROM model_ready.view_contracts WHERE relation_name = %s",
                    (spec.relation,),
                )
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    real_source_cls(cli_client, inventory_timeout_ms=2000).inventory(spec)
                cli_conn.rollback()
    finally:
        for conn in opened_connections:
            try:
                conn.close()
            except Exception:
                pass

    # pg8000-shaped connection adapter in REPEATABLE READ / SERIALIZABLE.
    for isolation in ("REPEATABLE READ", "SERIALIZABLE"):
        with (
            intake_blank_db.connect() as other,
            intake_blank_db.connect() as killer,
            intake_blank_db.connect(autocommit=False) as raw_conn,
        ):
            installer = _PsycopgClient(other)
            _install_first(installer, spec)

            # Unmodified _QmarkQueryClient over pg8000 fails closed in fixed snapshots.
            unverified_pg8000 = _QmarkQueryClient(_Pg8000ConnectionAdapter(raw_conn))
            raw_conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
            with pytest.raises(
                ModelReadyDataError, match="MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE"
            ):
                PostgresModelReadySource(unverified_pg8000).inventory(spec)
            raw_conn.rollback()

            client = _VerifyingPg8000Client(
                _Pg8000ConnectionAdapter(raw_conn),
                verification_connection_factory=lambda timeout_ms: _Pg8000ConnectionAdapter(
                    intake_blank_db.connect(
                        autocommit=False,
                        connect_timeout=max(1, (int(timeout_ms) + 999) // 1000),
                    )
                ),
            )
            source = PostgresModelReadySource(client)

            # Pure locks succeed without false rejection.
            for lock_clause in ("FOR UPDATE", "FOR NO KEY UPDATE"):
                raw_conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                other.execute("BEGIN")
                other.execute(
                    f"SELECT * FROM model_ready.view_contracts WHERE relation_name = %s {lock_clause}",
                    (spec.relation,),
                )
                other.execute("COMMIT")
                ok = source.inventory(spec)
                assert (ok.installer_sha256, ok.total_row_count) == ("1" * 64, 1)
                raw_conn.rollback()

            # Committed DELETE is refused.
            raw_conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
            client.query_one("SELECT relation_name FROM model_ready.view_contracts")
            other.execute(
                "DELETE FROM model_ready.view_contracts WHERE relation_name = %s",
                (spec.relation,),
            )
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)
            raw_conn.rollback()

            # Verification lock timeout via pg8000 SQLSTATE dict is classified cleanly.
            import time

            _install_first(installer, spec)
            watchdog_fired: list[bool] = []
            watchdog = threading.Timer(
                10,
                lambda _wf=watchdog_fired, _k=killer: (
                    _wf.append(True),
                    _k.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    ),
                ),
            )
            locker_thread: list[threading.Thread] = []
            locked = [False]

            def _hold_exclusive_lock(_o=other) -> None:
                try:
                    _o.execute("SET lock_timeout = '10s'")
                    _o.execute("BEGIN")
                    _o.execute("LOCK TABLE model_ready.view_contracts IN ACCESS EXCLUSIVE MODE")
                except Exception:
                    pass
                finally:
                    try:
                        _o.execute("ROLLBACK")
                    except Exception:
                        pass

            def lock_registry(
                _locked=locked,
                _lt=locker_thread,
                _fn=_hold_exclusive_lock,
                _k=killer,
                _wd=watchdog,
            ) -> None:
                if _locked[0]:
                    return
                _locked[0] = True
                thread = threading.Thread(target=_fn, daemon=True)
                _lt.append(thread)
                thread.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    row = _k.execute(
                        "SELECT 1 FROM pg_locks "
                        "WHERE relation = 'model_ready.view_contracts'::regclass "
                        "AND mode = 'AccessExclusiveLock' AND NOT granted"
                    ).fetchone()
                    if row is not None:
                        break
                    time.sleep(0.01)
                _wd.start()

            try:
                raw_conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}, READ ONLY")
                client.query_one("SELECT relation_name FROM model_ready.view_contracts")
                with monkeypatch.context() as patch:
                    _around_stats(patch, client, spec, after=lock_registry)
                    with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
                        PostgresModelReadySource(client, inventory_timeout_ms=500).inventory(spec)
                raw_conn.rollback()
            finally:
                watchdog.cancel()
                raw_conn.rollback()
                for thread in locker_thread:
                    thread.join(timeout=5)
            assert locked[0]
            assert not watchdog_fired


@pytest.mark.requires_live_env
@pytest.mark.parametrize("adapter", ("cli", "engine"))
@pytest.mark.parametrize("branch", ("relation_missing", "columns_missing"))
def test_postgresql_read_committed_missing_branches_reject_aba_reinstall(
    intake_blank_db, monkeypatch, adapter: str, branch: str
) -> None:
    """Missing-relation and missing-columns checks reject A -> B -> A reinstalls."""
    spec = MODEL_SPECS["forecastops"]
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, adapter) as (client, rollback),
    ):
        installer = _PsycopgClient(other)
        _install_first(installer, spec)
        original_body = installer.query_one(
            "SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,)
        )["body"]
        source = PostgresModelReadySource(client)
        interleaved = False

        if branch == "relation_missing":
            query_one = client.query_one

            def aba_around_regclass(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
                nonlocal interleaved
                if not interleaved and "to_regclass" in sql and params == (spec.relation,):
                    interleaved = True
                    with installer.transaction():
                        installer.execute(f"DROP VIEW {spec.relation}")
                        installer.execute(
                            "UPDATE model_ready.view_contracts "
                            "SET contract_state = 'BLOCKED', training_enabled = FALSE, "
                            "blocked_reason = 'B_DROPPED' WHERE relation_name = ?",
                            (spec.relation,),
                        )
                    row = query_one(sql, params)
                    assert row is None or not row.get("relation")
                    with installer.transaction():
                        installer.execute(f"CREATE VIEW {spec.relation} AS {original_body}")
                        installer.execute(
                            "UPDATE model_ready.view_contracts "
                            "SET contract_state = 'ACTIVE', training_enabled = TRUE, "
                            "blocked_reason = NULL, installer_sha256 = ? WHERE relation_name = ?",
                            ("1" * 64, spec.relation),
                        )
                    return row
                return query_one(sql, params)

            with monkeypatch.context() as patch:
                patch.setattr(client, "query_one", aba_around_regclass)
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)
        else:
            query = client.query

            def aba_around_columns(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
                nonlocal interleaved
                if not interleaved and "information_schema.columns" in sql:
                    interleaved = True
                    with installer.transaction():
                        installer.execute(
                            f"ALTER VIEW {spec.relation} RENAME COLUMN "
                            f"{spec.label_column} TO renamed_label"
                        )
                        installer.execute(
                            "UPDATE model_ready.view_contracts "
                            "SET contract_state = 'BLOCKED', training_enabled = FALSE, "
                            "blocked_reason = 'B_ALTERED' WHERE relation_name = ?",
                            (spec.relation,),
                        )
                    rows = query(sql, params)
                    assert spec.label_column not in {r["column_name"] for r in rows}
                    with installer.transaction():
                        installer.execute(
                            f"ALTER VIEW {spec.relation} RENAME COLUMN "
                            f"renamed_label TO {spec.label_column}"
                        )
                        installer.execute(
                            "UPDATE model_ready.view_contracts "
                            "SET contract_state = 'ACTIVE', training_enabled = TRUE, "
                            "blocked_reason = NULL, installer_sha256 = ? WHERE relation_name = ?",
                            ("1" * 64, spec.relation),
                        )
                    return rows
                return query(sql, params)

            with monkeypatch.context() as patch:
                patch.setattr(client, "query", aba_around_columns)
                with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                    source.inventory(spec)

        assert interleaved
        assert _statement_timeout(client) == "0"
        rollback()
        recovered = source.inventory(spec)
        assert (recovered.installer_sha256, recovered.total_row_count) == ("1" * 64, 1)


@pytest.mark.requires_live_env
def test_postgresql_real_installer_listing_view_aba_is_rejected(
    intake_blank_db, monkeypatch
) -> None:
    """Real installer A -> B -> A drop/recreate on listing_property_valuation_view is refused."""
    spec = MODEL_SPECS["listing_property_avm"]
    expected_sha = hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest()
    create_official_tables_sql = """
        CREATE SCHEMA IF NOT EXISTS external_data;
        CREATE TABLE IF NOT EXISTS external_data.real_estate_ingestion_runs AS SELECT
            'official-run'::text AS run_id, '25119'::text AS dataset_id,
            'tw_moi_lvr_land_a'::text AS source_id,
            'government-open-data-license-v1'::text AS license_id,
            'official-v1'::text AS parser_version, repeat('a', 64)::text AS schema_sha256,
            ('tw_moi_lvr_land_a:sha256:' || repeat('b', 64))::text AS source_snapshot_id,
            '2026-06-01T00:00:00Z'::timestamptz AS fetched_at, 'SUCCEEDED'::text AS status;
        CREATE TABLE external_data.real_estate_transactions AS SELECT
            'official-run'::text AS last_seen_run_id, 'sale-1'::text AS transaction_id,
            'tw_moi_lvr_land_a'::text AS source_id, 'taipei-2026'::text AS authority_partition,
            'record-1'::text AS source_record_id, 'variant-1'::text AS source_variant_id,
            2000 AS completion_year, 1 AS completion_month,
            '2000-01-01'::date AS completion_date, '2026-05-01'::date AS transaction_date,
            NULL::boolean AS has_elevator, 'Taipei'::text AS municipality,
            'Xinyi'::text AS district, 'land-and-building'::text AS transaction_target,
            10000000::numeric AS total_price_twd, 20::numeric AS land_area_sqm,
            80::numeric AS building_area_sqm, 2 AS room_count, 1 AS hall_count,
            1 AS bathroom_count, 'apartment'::text AS building_type,
            'residential'::text AS main_use, 'concrete'::text AS main_material,
            NULL::numeric AS parking_area_sqm;
    """
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, "engine") as (engine, _),
    ):
        _install_forecast_canonical_schema(other)
        other.execute(create_official_tables_sql)
        installer = _PsycopgClient(other)
        ModelReadyViewInstaller(installer).install()

        query_one = engine.query_one
        interleaved = False

        def aba_around_regclass(sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            nonlocal interleaved
            if not interleaved and "to_regclass" in sql and params == (spec.relation,):
                interleaved = True
                # B: remove official table and reinstall -> DROP VIEW + BLOCKED contract.
                other.execute("DROP TABLE external_data.real_estate_transactions CASCADE")
                ModelReadyViewInstaller(installer).install()
                row = query_one(sql, params)
                assert row is None or not row.get("relation")
                # A2: restore official table and reinstall -> identical view + ACTIVE contract.
                other.execute(create_official_tables_sql)
                ModelReadyViewInstaller(installer).install()
                return row
            return query_one(sql, params)

        source = PostgresModelReadySource(engine)
        with monkeypatch.context() as patch:
            patch.setattr(engine, "query_one", aba_around_regclass)
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                source.inventory(spec)

        assert interleaved
        assert _statement_timeout(engine) == "0"
        recovered = source.inventory(spec)
        assert recovered.relation_exists is True
        assert recovered.contract_trainable is True
        assert recovered.installer_sha256 == expected_sha


@pytest.mark.parametrize("limit", (0, -1))
def test_inventory_timeout_cannot_be_disabled(limit: int) -> None:
    with pytest.raises(ModelTrainingConfigurationError, match="must be positive"):
        PostgresModelReadySource(object(), inventory_timeout_ms=limit)  # type: ignore[arg-type]


def _install_forecast_view_over_store_days(client: _PsycopgClient) -> None:
    """The shipped view body over a plain table, so every input state is reachable."""
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    start = sql.index("CREATE OR REPLACE VIEW model_ready.forecast_training_view AS")
    body = sql[start : sql.index("COMMENT ON VIEW model_ready.forecast_training_view", start)]
    client.execute(
        "CREATE SCHEMA model_ready; "
        "CREATE TABLE model_ready.view_contracts (relation_name text, view_version text, "
        "contract_state text, training_enabled boolean, blocked_reason text, installer_sha256 text); "
        "CREATE TABLE model_ready.forecast_store_days (calendar_timezone text, tenant_id uuid, "
        "store_id uuid, business_date date, daily_net_revenue double precision, "
        "source_snapshot_ids text[], lineage_complete boolean, source_run_complete boolean, "
        "source_scope_settled boolean, label_maturity_time timestamptz, "
        "data_quality_score double precision, digest_evidence_complete boolean, "
        "digest_mismatched_snapshot_ids text[]); " + body
    )
    spec = MODEL_SPECS["forecastops"]
    client.execute(
        "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', TRUE, NULL, ?)",
        (spec.relation, spec.expected_view_version, "a" * 64),
    )


def _expected_forecast_row(days: dict[date, dict[str, Any]], day: date) -> dict[str, Any]:
    """The 28-day lookback contract, stated by calendar date for one store."""
    target = days[day]
    prior = [days[at] for back in range(28, 0, -1) if (at := day - timedelta(days=back)) in days]
    week = [days[at] for back in range(7, 0, -1) if (at := day - timedelta(days=back)) in days]

    def mean(rows: list[dict[str, Any]]) -> float | None:
        return sum(row["revenue"] for row in rows) / len(rows) if rows else None

    lag_1 = days.get(day - timedelta(days=1), {}).get("revenue")
    lag_7 = days.get(day - timedelta(days=7), {}).get("revenue")
    complete = [row for row in prior if row["lineage"] and row["run"]]
    snapshots = sorted({value for row in (*prior, target) for value in row["snapshots"] or ()})
    mismatched = {value for row in (*prior, target) for value in row["mismatched"] or ()}
    measured = bool(snapshots) and all(row["evidence"] for row in (*prior, target))
    prior_maturity = max((row["mature"] for row in prior), default=None)
    checks = (
        target["lineage"], target["run"], target["settled"],
        bool(snapshots) or None,  # cardinality(NULL) is unknown, not zero
        len(prior) == 28, len(complete) == 28, lag_1 is not None, lag_7 is not None,
        not mismatched,
    )
    return {
        "revenue_lag_1": lag_1,
        "revenue_lag_7": lag_7,
        "rolling_mean_7": mean(week),
        "rolling_mean_28": mean(prior),
        "source_snapshot_ids": snapshots or None,
        "prior_feature_maturity_time": prior_maturity,
        "feature_snapshot_time": max(filter(None, (target["mature"], prior_maturity))),
        "confidence": (len(snapshots) - len(mismatched)) / len(snapshots) if measured else None,
        "is_training_eligible": False if False in checks else None if None in checks else True,
    }


@pytest.mark.requires_live_env
def test_postgresql_forecast_lookback_is_calendar_exact_and_reads_its_source_once(
    intake_blank_db,
) -> None:
    start = date(2026, 1, 1)
    tenant, other_tenant = _uuid("tenant:lookback"), _uuid("tenant:lookback-other")
    # Each store is 70 days with one kind of defect; the overrides name the day.
    defects: dict[tuple[UUID, UUID], dict[int, dict[str, Any] | None]] = {
        (tenant, _uuid("store:clean")): {},
        # Same store id in another tenant must not lend its history.
        (other_tenant, _uuid("store:clean")): {day: None for day in range(40)},
        # One missing day, two isolated days, and a hole wider than the window.
        (tenant, _uuid("store:sparse")): {
            day: None for day in (5, 36, *range(38, 69)) if day != 45
        },
        (tenant, _uuid("store:incomplete")): {30: {"run": False}, 31: {"lineage": False, "snapshots": None}},
        (tenant, _uuid("store:unknown")): {35: {"run": None}, 69: {"run": None}},
        (tenant, _uuid("store:unsettled")): {day: {"settled": False} for day in range(70)},
        (tenant, _uuid("store:no-lineage")): {day: {"snapshots": None} for day in range(70)},
        # Days 14 and 16 name the same shared snapshot: one mismatch, not two.
        (tenant, _uuid("store:mismatched")): {
            14: {"mismatched": [str(_uuid("snap:7:week-2"))]},
            16: {"mismatched": [str(_uuid("snap:7:week-2")), str(_uuid("snap:7:16"))]},
        },
        (tenant, _uuid("store:no-digests")): {40: {"evidence": False}},
    }
    history: dict[tuple[UUID, UUID], dict[date, dict[str, Any]]] = {}
    for index, (key, overrides) in enumerate(defects.items()):
        history[key] = {
            start + timedelta(days=day): {
                "revenue": float(1000 * index + day * day % 101),
                # Shared across neighbours and repeated, so only distinct ids survive.
                "snapshots": [str(_uuid(f"snap:{index}:{part}")) for part in (day, f"week-{day // 7}")],
                "lineage": True, "run": True, "settled": True, "evidence": True, "mismatched": None,
                # Not monotonic in date: the latest prior maturity is not always yesterday's.
                "mature": _utc_at(start + timedelta(days=day + 1), (day * 7) % 24),
                **(overrides.get(day) or {}),
            }
            for day in range(70)
            if overrides.get(day, {}) is not None
        }
    spec = MODEL_SPECS["forecastops"]
    with intake_blank_db.connect() as connection:
        client = _PsycopgClient(connection)
        _install_forecast_view_over_store_days(client)
        for (tenant_id, store_id), days in history.items():
            for day, row in days.items():
                for zone, revenue in (("UTC", row["revenue"]), ("Asia/Taipei", -1.0)):
                    client.execute(
                        "INSERT INTO model_ready.forecast_store_days "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)",
                        (zone, tenant_id, store_id, day, revenue, row["snapshots"],
                         row["lineage"], row["run"], row["settled"], row["mature"],
                         row["evidence"], row["mismatched"]),
                    )
        expected = {
            (*key, day): _expected_forecast_row(days, day)
            for key, days in history.items() for day in days
        }
        actual = client.query(f"SELECT * FROM {spec.relation}")
        assert len(actual) == len(expected)
        for row in actual:
            want = expected[row["tenant_id"], row["store_id"], row["date"]]
            assert {name: row[name] for name in want} == want, row["entity_id"]

        assert {row["confidence"] for row in expected.values()} > {None, 1.0}
        verdicts = [row["is_training_eligible"] for row in expected.values()]
        statements: list[tuple[str, tuple[Any, ...]]] = []
        query_one = client.query_one
        client.query_one = lambda sql, params=(): (  # type: ignore[method-assign]
            statements.append((sql, params)) or query_one(sql, params)
        )
        inventory = PostgresModelReadySource(client).inventory(spec)
        assert inventory.total_row_count == len(verdicts)
        assert inventory.eligible_row_count == verdicts.count(True) > 0
        assert inventory.ineligible_row_count == verdicts.count(False) > 0
        assert inventory.unknown_eligibility_row_count == verdicts.count(None) > 0

        # The inventory needs every row's verdict, so its cost is the view's
        # lookback. No stored or materialized history may be re-read per row.
        [(sql, params)] = [item for item in statements if spec.relation in item[0]]
        plan = client.query_one("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)["QUERY PLAN"][0]

        def nodes(node: dict[str, Any]):
            yield node
            for child in node.get("Plans", ()):
                yield from nodes(child)

        scans = [
            (node.get("Relation Name") or node["CTE Name"], node["Actual Loops"])
            for node in nodes(plan["Plan"])
            if "Relation Name" in node or "CTE Name" in node
        ]
        assert [scan for scan in scans if scan[0] == "forecast_store_days"] == [("forecast_store_days", 1)]
        assert {loops for _, loops in scans} == {1}


def test_classifier_refuses_transactions_without_an_explained_reason() -> None:
    readback = _load_readback()
    store_id = str(_uuid("store:unexplained"))
    day = date(2026, 3, 1)
    with pytest.raises(readback.SimulatedDataValidationError, match="UNEXPLAINED_TRANSACTION_STATUS"):
        readback.classify_forecast_store_day_observations(
            store_inventory=[{"store_id": store_id, "source_store_id": "U-1"}],
            first_utc_date=day,
            last_utc_date=day,
            # Two transactions but only one is accounted for by a known reason.
            daily_txn_stats={(store_id, day): {"total_txns": 2, "failed_txns": 1}},
            settled_utc_dates={day},
            store_day_rows={},
            training_rows={},
        )


def _cli_pass(*, resume: bool, processed: int = 5, checksum: str = "c1") -> dict[str, Any]:
    runs = [
        {
            "run_id": f"run-{resume}-{key}",
            "source_kind": kind,
            "partition_key": key,
            "status": "SUCCEEDED",
            "processed_count": processed,
            "resumed_from": None,
            "reconciliation": {
                "reconciled": True,
                "source_total": processed,
                "canonical_count": processed,
                "source_checksum": checksum,
                "canonical_checksum": checksum,
            },
        }
        for kind, key in (("place", "ref"), ("orders", "2026-03-01"), ("orders", "2026-03-02"))
    ]
    argv = [] if resume else ["--no-resume"]
    return {"argv": argv, "exit_code": 0, "status": "SUCCEEDED", "runs": runs}


def _readback_state(snapshot_id: str = "ds_same", lineage_records: int = 1) -> dict[str, Any]:
    return {
        "canonical": {"transactions": 10, "order_lineage_rows": 10, "every_order_landed_once": True},
        "canonical_clocks": {"max_observation_time": "2026-03-03T00:00:00+00:00"},
        "forecast_store_days_utc": {"rows": 4},
        "forecast_training_view": {"rows": 4, "eligible_rows": 3},
        "observation_status_audit": {"totals_by_status": {"positive_revenue": 4}},
        "segment_quality_report": {"by_horizon": {"4": {"row_count": 3}}},
        "training_contract": {
            "status": "loaded",
            "daily_rows": 3,
            "horizon_rows": 3,
            "horizon_rows_by_weeks": {"4": 3},
            "minimum_rows_met": True,
        },
        "dataset_snapshot": {
            "status": "materialized",
            "dataset_snapshot_id": snapshot_id,
            "row_count": 3,
            "entity_count": 3,
            "training_record_count": 3,
            "excluded_record_count": 0,
            "source_snapshot_count": 10,
            "content_sha256_excluding_clocks": "content",
            "lineage_record_count": lineage_records,
            "reloaded_matches_original": True,
        },
    }


def test_rerun_idempotency_requires_a_nonempty_full_replay_of_the_same_batch() -> None:
    readback = _load_readback()
    first = readback.summarize_backfill_cli_pass([_cli_pass(resume=True)], resume=True)
    second = readback.summarize_backfill_cli_pass([_cli_pass(resume=False)], resume=False)
    ok = readback.evaluate_rerun_idempotency(
        first_pass=first, second_pass=second, first_state=_readback_state(), second_state=_readback_state()
    )
    assert ok["idempotent"] is True and ok["failed_checks"] == []

    def failed(**overrides: Any) -> list[str]:
        kwargs = {
            "first_pass": first,
            "second_pass": second,
            "first_state": _readback_state(),
            "second_state": _readback_state(),
            **overrides,
        }
        result = readback.evaluate_rerun_idempotency(**kwargs)
        assert result["idempotent"] is False
        return result["failed_checks"]

    # Default resume reprocesses nothing after a complete first pass.
    resumed_empty = readback.summarize_backfill_cli_pass(
        [_cli_pass(resume=True, processed=0)], resume=True
    )
    assert {"second_pass_is_full_replay", "second_pass_processed_nonempty"} <= set(
        failed(second_pass=resumed_empty)
    )
    # A different source batch must not count as a replay of the first.
    other_batch = readback.summarize_backfill_cli_pass(
        [_cli_pass(resume=False, checksum="c2")], resume=False
    )
    assert failed(second_pass=other_batch) == ["same_source_batch_checksums"]
    # Snapshot identity, single lineage and durable reload are all required.
    assert failed(second_state=_readback_state(snapshot_id="ds_other", lineage_records=2)) == [
        "dataset_snapshot_id",
        "single_lineage_record",
    ]
    not_reloaded = _readback_state()
    not_reloaded["dataset_snapshot"]["reloaded_matches_original"] = False
    assert failed(second_state=not_reloaded) == ["snapshot_reloads_match"]
    moved_clocks = _readback_state()
    moved_clocks["canonical_clocks"] = {"max_observation_time": "2026-03-04T00:00:00+00:00"}
    assert failed(second_state=moved_clocks) == ["canonical_availability_clocks"]
    drifted_segments = _readback_state()
    drifted_segments["segment_quality_report"] = {"by_horizon": {"4": {"row_count": 2}}}
    assert failed(second_state=drifted_segments) == ["segment_quality_report"]


def test_readback_main_exits_nonzero_when_rerun_is_not_idempotent(monkeypatch, tmp_path) -> None:
    readback = _load_readback()
    first = readback.summarize_backfill_cli_pass([_cli_pass(resume=True)], resume=True)
    receipt = {
        "canonical": {"every_order_landed_once": True},
        "training_contract": {"minimum_rows_met": True},
        "order_runs": {"statuses": {"SUCCEEDED": 2}},
        "backfill_passes": {"first": first, "second": None},
        "dataset_snapshot": {"status": "materialized", "reloaded_matches_original": True},
    }
    assert readback.readback_receipt_failures(receipt, verify_rerun=False) == []
    assert readback.readback_receipt_failures(receipt, verify_rerun=True) == ["RERUN_NOT_VERIFIED"]

    non_idempotent = {
        **receipt,
        "rerun_idempotency": {
            "verified": True,
            "idempotent": False,
            "failed_checks": ["dataset_snapshot_id"],
        },
    }
    monkeypatch.setattr(readback, "run", lambda args: dict(non_idempotent))
    out = tmp_path / "receipt.json"
    argv = ["--admin-dsn", "postgresql://unused", "--scratch", str(tmp_path), "--out", str(out)]
    assert readback.main([*argv, "--verify-rerun"]) == 1
    written = json.loads(out.read_text())
    assert written["exit_failures"] == ["RERUN_NOT_IDEMPOTENT:dataset_snapshot_id"]

    monkeypatch.setattr(readback, "run", lambda args: dict(receipt))
    assert readback.main(argv) == 0


def _order(source_id: str, *, amount: int = 100, **extra: Any) -> dict[str, Any]:
    return {
        "_id": source_id,
        "orderId": source_id,
        "merchant": "replay-merchant",
        "place": "replay-place",
        "state": "TRADE_SUCCESS",
        "amount": amount,
        "currency": "TWD",
        "payment": {"payGateway": "linepay"},
        "createdAt": "2026-03-01T02:00:00Z",
        "updatedAt": "2026-03-01T02:05:00Z",
        **extra,
    }


@pytest.mark.requires_live_env
def test_canonical_store_keeps_availability_only_for_exact_transaction_replays(
    intake_blank_db,
) -> None:
    """Same tenant + same authority snapshot + same content keeps its clocks; updates advance them."""
    from apps.data_platform.config import DataPlaneConfig
    from apps.data_platform.contracts import SourceKind
    from apps.data_platform.identifiers import transaction_id_for_source
    from apps.data_platform.source import envelope_for_document
    from apps.data_platform.store import PsycopgCanonicalStore

    migrations = Path(__file__).resolve().parents[2] / "infra/db/migrations"
    with intake_blank_db.connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Full canonical migrations require PostGIS; bundled pgserver lacks it")
        for name in (
            "000001_baseline_canonical_schema.sql",
            "000002_data_domain_canonical_entities.sql",
        ):
            connection.execute((migrations / name).read_text(encoding="utf-8"))
        connection.commit()
    store = PsycopgCanonicalStore(
        DataPlaneConfig(
            mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
            postgres_dsn="postgresql://simulated@sql.example/oday",
        ),
        connection_factory=intake_blank_db.connect,
    )
    store.install()
    base = datetime(2026, 3, 2, tzinfo=UTC)

    def land(kind: SourceKind, document: dict[str, Any], hour: int) -> Any:
        run_id = str(uuid5(UUID(int=7), f"{kind.value}:{document['_id']}:{hour}"))
        observed = base + timedelta(hours=hour)
        store.begin_run(run_id, kind, "2026-03-01", None, observed)
        envelope = envelope_for_document(kind, document, run_id=run_id, observed_at=observed)
        return store.apply_batch(kind, [envelope], partition_key="2026-03-01")

    def execute(statement: str, *params: Any) -> None:
        with intake_blank_db.connect() as connection:
            connection.execute(statement, params)
            connection.commit()

    def read(source_id: str) -> dict[str, Any]:
        with intake_blank_db.connect() as connection:
            row = connection.execute(
                "SELECT txn.observation_time, txn.ingested_at, txn.net_amount, "
                "txn.transaction_status, auth.source_kind, "
                "(SELECT count(*) FROM data_plane.canonical_lineage AS lineage "
                " WHERE lineage.canonical_id = txn.transaction_id) "
                "FROM core.transactions AS txn "
                "JOIN data_plane.transaction_authority AS auth USING (transaction_id) "
                "WHERE txn.transaction_id = %s",
                (transaction_id_for_source(source_id),),
            ).fetchone()
        assert row is not None
        return dict(
            zip(("observed", "ingested", "net", "status", "authority", "lineage"), row, strict=True)
        )

    def assert_available_at(source_id: str, hour: int) -> dict[str, Any]:
        state = read(source_id)
        assert state["observed"] == state["ingested"] == base + timedelta(hours=hour)
        return state

    assert land(
        SourceKind.MERCHANT,
        {"_id": "replay-merchant", "companyName": "Replay", "country": "TW", "currency": "TWD",
         "operation": "active", "createdAt": "2026-01-01T00:00:00Z"},
        0,
    ).valid_loaded == 1
    assert land(
        SourceKind.PLACE,
        {"_id": "replay-place", "merchant": "replay-merchant", "title": "Replay store",
         "operation": "active", "type": "laundry", "address": "台北市信義區信義路五段7號",
         "createdAt": "2026-01-01T00:00:00Z"},
        0,
    ).valid_loaded == 1

    # Exact replay, twice: nothing about the stored transaction moves.
    assert land(SourceKind.ORDERS, _order("order-1"), 1).valid_loaded == 1
    first = assert_available_at("order-1", 1)
    for hour in (2, 3):
        assert land(SourceKind.ORDERS, _order("order-1"), hour).valid_loaded == 1
        assert read("order-1") == first
    assert first["lineage"] == 1

    # Changed content is an update, and so is a later return to the old content.
    land(SourceKind.ORDERS, _order("order-1", amount=120), 4)
    assert assert_available_at("order-1", 4)["net"] == 120
    land(SourceKind.ORDERS, _order("order-1"), 5)
    assert assert_available_at("order-1", 5)["net"] == 100

    # New source evidence is an update even when every projected value is equal.
    land(SourceKind.ORDERS, _order("order-2"), 1)
    land(SourceKind.ORDERS, _order("order-2", transactionId="gateway-2"), 6)
    assert assert_available_at("order-2", 6)["lineage"] == 2

    # A stored row that no longer matches the projection is corrected, not skipped.
    land(SourceKind.ORDERS, _order("order-3"), 1)
    execute(
        "UPDATE core.transactions SET transaction_status = 'voided' WHERE transaction_id = %s",
        transaction_id_for_source("order-3"),
    )
    land(SourceKind.ORDERS, _order("order-3"), 7)
    assert assert_available_at("order-3", 7)["status"] == "succeeded"

    # Promotion to a higher authority is an update; the superseded source is refused.
    lower = {**_order("order-4"), "status": "succeeded", "amountPaid": 100, "payGateway": "linepay"}
    assert land(SourceKind.TRANSACTION, lower, 1).valid_loaded == 1
    assert assert_available_at("order-4", 1)["authority"] == "transaction"
    land(SourceKind.ORDERS, _order("order-4"), 8)
    assert assert_available_at("order-4", 8)["authority"] == "orders"
    refused = land(SourceKind.TRANSACTION, lower, 9)
    assert (refused.valid_loaded, refused.quarantined_count) == (0, 1)
    assert assert_available_at("order-4", 8)["authority"] == "orders"

    # Lineage recorded for another tenant is never accepted as a replay.
    land(SourceKind.ORDERS, _order("order-5"), 1)
    before = read("order-5")
    other_tenant = _uuid("tenant:replay-other")
    execute(
        "INSERT INTO core.tenants (tenant_id, tenant_name) VALUES (%s, 'Replay other')",
        other_tenant,
    )
    execute(
        "UPDATE data_plane.canonical_lineage SET tenant_id = %s WHERE canonical_id = %s",
        other_tenant,
        transaction_id_for_source("order-5"),
    )
    with pytest.raises(ValueError, match="conflicts with its recorded canonical lineage"):
        land(SourceKind.ORDERS, _order("order-5"), 10)
    assert read("order-5") == before


def _forget_order_digests(monkeypatch: pytest.MonkeyPatch, *, when: Any) -> None:
    """After a run completes, leave the database without orders digests, as legacy runs are."""
    from apps.data_platform.store import PsycopgCanonicalStore

    complete_run = PsycopgCanonicalStore.complete_run

    def complete_without_digests(self: Any, *args: Any, **kwargs: Any) -> None:
        complete_run(self, *args, **kwargs)
        if when():
            with self._connect() as connection:
                connection.execute(
                    "UPDATE data_plane.ingestion_runs SET canonical_checksum = NULL "
                    "WHERE source_kind = 'orders' AND canonical_checksum IS NOT NULL"
                )

    monkeypatch.setattr(PsycopgCanonicalStore, "complete_run", complete_without_digests)


@pytest.mark.requires_live_env
def test_readback_cli_reports_unmeasured_quality_without_admitting_snapshot(
    intake_pg_server, tmp_path, monkeypatch
) -> None:
    """Real runs that recorded no canonical digest leave every row unmeasured."""
    import psycopg

    with intake_pg_server.connect(intake_pg_server.admin_params["dbname"]) as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Readback CLI canonical migrations require PostGIS")
    readback = _load_readback()
    _forget_order_digests(monkeypatch, when=lambda: True)
    out = tmp_path / "rejected.json"
    scratch = tmp_path / "scratch"
    result = readback.main([
        "--admin-dsn", psycopg.conninfo.make_conninfo(**intake_pg_server.admin_params),
        "--stores", "2", "--order-days", "120", "--verify-rerun",
        "--scratch", str(scratch), "--out", str(out),
    ])

    assert result == 1
    receipt = json.loads(out.read_text())
    assert receipt["canonical"]["every_order_landed_once"] is True
    contract = receipt["training_contract"]
    rows = contract["horizon_rows"]
    assert rows == sum(contract["horizon_rows_by_weeks"].values()) > 0
    assert receipt["dataset_snapshot"] == {
        "status": "rejected",
        "reason": "DATASET_QUALITY_ADMISSION_REJECTED",
        "candidate_rows": rows,
        "rows_with_missing_quality": rows,
        "missing_field_counts": {"confidence": rows},
        "admitted_horizon_rows": 0,
    }
    assert "DATASET_QUALITY_ADMISSION_REJECTED" in receipt["exit_failures"]
    assert "DATASET_SNAPSHOT_NOT_REPRODUCED" in receipt["exit_failures"]
    assert "RERUN_NOT_VERIFIED" in receipt["exit_failures"]
    assert receipt["backfill_passes"]["second"] is None
    assert "rerun_idempotency" not in receipt
    assert "cross_module_reconciliation" not in receipt
    assert "cohort_denominators" not in receipt
    assert receipt["proves_training_or_model_quality"] is False
    assert receipt["disposable_database_dropped"] is True
    assert not list(scratch.glob("snapshot_*.sqlite3"))


@pytest.mark.requires_live_env
def test_readback_cli_never_reports_a_rejected_replay_as_idempotent(
    intake_pg_server, tmp_path, monkeypatch
) -> None:
    """The first pass is measured and admitted; the digests are gone by the replay."""
    import psycopg

    with intake_pg_server.connect(intake_pg_server.admin_params["dbname"]) as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Readback CLI canonical migrations require PostGIS")
    readback = _load_readback()
    real_backfill = readback.backfill.main
    replayed: list[bool] = []

    def track_replay(argv: list[str]) -> int:
        if "--no-resume" in argv:
            replayed.append(True)
        return real_backfill(argv)

    monkeypatch.setattr(readback.backfill, "main", track_replay)
    _forget_order_digests(monkeypatch, when=lambda: bool(replayed))
    out = tmp_path / "rejected-replay.json"
    scratch = tmp_path / "scratch"
    result = readback.main([
        "--admin-dsn", psycopg.conninfo.make_conninfo(**intake_pg_server.admin_params),
        "--stores", "2", "--order-days", "120", "--verify-rerun",
        "--scratch", str(scratch), "--out", str(out),
    ])

    assert result == 1
    assert replayed
    receipt = json.loads(out.read_text())
    assert receipt["dataset_snapshot"]["status"] == "materialized"
    assert receipt["cross_module_reconciliation"]["forecast"]["dataset_snapshot_id"] == (
        receipt["dataset_snapshot"]["dataset_snapshot_id"]
    )
    rows = receipt["training_contract"]["horizon_rows"]
    rerun = receipt["rerun_idempotency"]
    assert rerun["rejected_snapshot"] == {
        "status": "rejected",
        "reason": "DATASET_QUALITY_ADMISSION_REJECTED",
        "candidate_rows": rows,
        "rows_with_missing_quality": rows,
        "missing_field_counts": {"confidence": rows},
        "admitted_horizon_rows": 0,
    }
    assert rerun["idempotent"] is False
    # The replayed orders still match; only the refused snapshot breaks idempotency.
    assert rerun["checks"]["canonical_counts"] is True
    assert rerun["checks"]["same_source_batch_checksums"] is True
    assert {
        "dataset_snapshot_id",
        "snapshot_reloads_match",
        "cross_module_reconciliation_sha256",
        "cross_module_forecast_snapshot_id_matches_persisted",
    } <= set(rerun["failed_checks"])
    [failure] = receipt["exit_failures"]
    assert failure.startswith("RERUN_NOT_IDEMPOTENT:")
    assert receipt["disposable_database_dropped"] is True
    assert not list(scratch.glob("snapshot_*.sqlite3"))


@pytest.mark.requires_live_env
def test_readback_cli_full_replay_on_isolated_postgresql(
    intake_pg_server, tmp_path, monkeypatch
) -> None:
    """Drive the real readback CLI: backfill.main -> views -> load -> snapshot, twice.

    The second pass is a full ``--no-resume`` replay of the same batch. It must
    re-project every record and still reproduce the same dataset_snapshot_id with
    one lineage record. If the source content really changed in between, the same
    command must report a non-idempotent rerun and exit non-zero. Admission uses
    the confidence measured from the digests the real pipeline recorded.
    """
    import psycopg

    with intake_pg_server.connect(intake_pg_server.admin_params["dbname"]) as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Readback CLI canonical migrations require PostGIS; bundled pgserver lacks it")
    readback = _load_readback()
    admin_dsn = psycopg.conninfo.make_conninfo(**intake_pg_server.admin_params)
    common = ["--admin-dsn", admin_dsn, "--stores", "2", "--order-days", "120"]

    single_out = tmp_path / "single.json"
    assert readback.main(
        [*common, "--scratch", str(tmp_path / "s1"), "--out", str(single_out)]
    ) == 0
    single = json.loads(single_out.read_text())
    assert single["exit_failures"] == []
    assert single["disposable_database_dropped"] is True
    assert single["canonical"]["every_order_landed_once"] is True
    assert single["backfill_passes"]["second"] is None
    first_only = single["backfill_passes"]["first"]
    assert first_only["all_exit_zero"] and first_only["all_partitions_succeeded_and_reconciled"]
    assert first_only["order_processed_total"] >= single["source"]["orders"] > 0
    assert single["training_contract"]["minimum_rows_met"] is True
    assert single["dataset_snapshot"]["status"] == "materialized"
    assert single["dataset_snapshot"]["reloaded_matches_original"] is True
    assert single["observation_status_audit"]["unknown_zero_filled_count"] == 0

    rerun_out = tmp_path / "rerun.json"
    assert readback.main(
        [*common, "--verify-rerun", "--scratch", str(tmp_path / "s2"), "--out", str(rerun_out)]
    ) == 0
    rerun_receipt = json.loads(rerun_out.read_text())
    first, second = (rerun_receipt["backfill_passes"][key] for key in ("first", "second"))
    assert "--no-resume" not in first["cli"][0]["argv"]
    assert all("--no-resume" in cli["argv"] for cli in second["cli"])
    assert second["resumed_partition_count"] == 0
    assert second["order_processed_total"] == first["order_processed_total"] > 0
    assert [p["partition_key"] for p in second["partitions"]] == [
        p["partition_key"] for p in first["partitions"]
    ]
    rerun = rerun_receipt["rerun_idempotency"]
    assert rerun["idempotent"] is True and rerun["failed_checks"] == []
    assert all(rerun["checks"].values())
    assert rerun["dataset_snapshot_ids"][0] == rerun["dataset_snapshot_ids"][1]
    assert rerun["lineage_record_count"] == 1
    first_clocks, second_clocks = rerun["clock_drift"]["canonical"]
    assert first_clocks == second_clocks
    assert rerun_receipt["exit_failures"] == []

    # Counterexample: one order is corrected at the source between the passes.
    databases: list[Any] = []

    class _CapturedDatabase(readback._Database):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            databases.append(self)

    real_backfill = readback.backfill.main
    corrected: list[str] = []

    def _correct_source_before_replay(argv: list[str]) -> int:
        if "--no-resume" in argv and not corrected:
            # The newest order only feeds labels. Correcting an older day would also
            # make later origins' features mature after their labels, which
            # expand_forecast_horizon_rows refuses before any receipt exists.
            order = max(
                (doc for doc in databases[0]["orders"].documents if doc["state"] == "TRADE_SUCCESS"),
                key=lambda doc: doc["createdAt"],
            )
            order["amount"] += 1
            corrected.append(str(order["_id"]))
        return real_backfill(argv)

    monkeypatch.setattr(readback, "_Database", _CapturedDatabase)
    monkeypatch.setattr(readback.backfill, "main", _correct_source_before_replay)
    changed_out = tmp_path / "changed.json"
    assert readback.main(
        [*common, "--verify-rerun", "--scratch", str(tmp_path / "s3"), "--out", str(changed_out)]
    ) == 1
    assert len(corrected) == 1
    changed = json.loads(changed_out.read_text())["rerun_idempotency"]
    assert changed["idempotent"] is False
    assert {
        "same_source_batch_checksums",
        "canonical_availability_clocks",
        "dataset_snapshot_id",
        "single_lineage_record",
    } <= set(changed["failed_checks"])
    assert changed["dataset_snapshot_ids"][0] != changed["dataset_snapshot_ids"][1]
