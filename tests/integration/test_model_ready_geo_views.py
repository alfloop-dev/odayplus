from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

import pytest

from apps.data_platform.contracts import BackfillWindow
from models.shared_ml.oss_estimators import (
    load_estimator_artifact,
    train_oss_estimator,
)
from modules.heatzone.domain import (
    score_heatzones_from_model_predictions,
    to_heatzone_model_row,
)
from modules.sitescore.domain import (
    RevenuePredictionBand,
    score_sites_from_model_predictions,
    to_sitescore_model_row,
)
from product_ops.data_platform.backfill import _windows
from product_ops.modeling.contracts import MODEL_SPECS, DataBounds
from product_ops.modeling.install_views import (
    ELIGIBILITY_PREREQUISITE_SQL,
    MODEL_READY_SQL_PATH,
    ModelReadyViewInstaller,
    ModelReadyViewInstallError,
)
from product_ops.modeling.release import (
    BoundedModelTrainingRelease,
    ProductionResources,
    prepare_model_rows,
)
from product_ops.modeling.release import main as release_main
from product_ops.modeling.storage import (
    EXCLUSION_REASON_CODES,
    INVENTORY_STATEMENT_TIMEOUT_MS,
    LoadedModelReadyRows,
    ModelReadyDataError,
    PostgresModelReadySource,
)

MODEL_READY_SQL = (
    Path(__file__).parents[2] / "product_ops/modeling/sql/model_ready_views.sql"
).read_text(encoding="utf-8")
NAMESPACE = UUID("f58c8d6c-baa1-4e58-9984-383fb725cd8a")
ORIGIN = date(2025, 4, 1)
H3_INDEX = "89263064c2fffff"
FUTURE_H3_INDEX = "89263064d37ffff"

pytestmark = pytest.mark.requires_live_env


def _id(value: str) -> UUID:
    return uuid5(NAMESPACE, value)


def _at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour=hour), tzinfo=UTC)


MODEL_SCORING_NOW = _at(ORIGIN + timedelta(days=30), 0)


class _PsycopgInstallationClient:
    def __init__(self, connection) -> None:
        self.connection = connection

    @contextmanager
    def transaction(self):
        with self.connection.transaction():
            yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.connection.execute(sql.replace("?", "%s"), params)

    def query(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql.replace("?", "%s"), params)
        columns = [column.name for column in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def query_one(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None:
        cursor = self.connection.execute(sql.replace("?", "%s"), params)
        row = cursor.fetchone()
        if row is None:
            return None
        return dict(
            zip(
                [column.name for column in cursor.description],
                row,
                strict=True,
            )
        )


@pytest.fixture
def inventory_source(intake_blank_db, request):
    """Isolated relation/contract inputs for the existing inventory, never DEV data."""
    spec = MODEL_SPECS[getattr(request, "param", "forecastops")]

    class RecordingClient(_PsycopgInstallationClient):
        def __init__(self, connection):
            super().__init__(connection)
            self.stats_calls = []

        def query_one(self, sql, params=()):
            if sql.startswith("WITH "):
                self.stats_calls.append((sql, params))
            return super().query_one(sql, params)

    with intake_blank_db.connect() as connection:
        client = RecordingClient(connection)
        client.execute("CREATE SCHEMA model_ready")
        client.execute(
            "CREATE TABLE model_ready.view_contracts (relation_name text, view_version text, "
            "contract_state text, training_enabled boolean, blocked_reason text, installer_sha256 text)"
        )
        client.execute(
            "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', true, NULL, ?)",
            (spec.relation, spec.expected_view_version, "a" * 64),
        )
        types = {
            spec.temporal_column: "timestamptz",
            spec.label_column: "numeric",
            "is_training_eligible": "boolean",
            "source_snapshot_ids": "text[]",
        }
        columns = ", ".join(f"{name} {types.get(name, 'text')}" for name in spec.required_columns)
        client.execute(f"CREATE TABLE {spec.relation} ({columns})")

        def seed(*rows):
            for index, overrides in enumerate(rows):
                values = {
                    "view_name": spec.relation.split(".")[1],
                    "view_version": spec.expected_view_version,
                    "entity_id": f"entity-{index:03d}",
                    spec.temporal_column: _at(ORIGIN + timedelta(days=index), 0),
                    "is_training_eligible": True,
                    spec.label_column: 100,
                    "source_snapshot_ids": ["shared", f"snapshot-{index}"],
                    "data_quality_score": "0",
                    "confidence": "0",
                    **({"tenant_id": f"tenant-{index % 2}"} if "tenant_id" in spec.required_columns else {}),
                    **overrides,
                }
                client.execute(
                    f"INSERT INTO {spec.relation} ({', '.join(values)}) "
                    f"VALUES ({', '.join('?' for _ in values)})",
                    tuple(values.values()),
                )

        yield spec, client, seed


@pytest.mark.parametrize("inventory_source", tuple(MODEL_SPECS), indirect=True)
def test_inventory_distinguishes_empty_ineligible_and_missing_labels(inventory_source) -> None:
    spec, client, seed = inventory_source
    source = PostgresModelReadySource(client)
    # Wrong version and wrong view must not enter even the denominator.
    seed({"view_version": "other-version"}, {"view_name": "other_view"})
    empty = source.inventory(spec)
    seed({"is_training_eligible": False}, {"is_training_eligible": None})
    excluded = source.inventory(spec)
    seed({spec.label_column: None})
    unlabeled = source.inventory(spec)

    assert empty.eligible_row_count == excluded.eligible_row_count == 0
    assert [item.total_row_count for item in (empty, excluded, unlabeled)] == [0, 2, 3]
    assert [item.eligible_row_count for item in (empty, excluded, unlabeled)] == [0, 0, 1]
    assert [item.eligible_unlabeled_row_count for item in (empty, excluded, unlabeled)] == [0, 0, 1]
    for item in (empty, excluded, unlabeled):
        assert not item.ready
        assert item.labeled_row_count == 0
        assert item.total_row_count == (
            item.eligible_row_count + item.ineligible_row_count + item.unknown_eligibility_row_count
        )
        assert item.eligible_row_count == item.labeled_row_count + item.eligible_unlabeled_row_count
    assert excluded.ineligible_row_count == excluded.unknown_eligibility_row_count == 1
    assert len(client.stats_calls) == 3
    # This relation has no exclusion_reason: the reasons stay unknown, never "none".
    for item in (empty, excluded, unlabeled):
        assert item.to_dict()["exclusion_reason_counts"] is None
        assert item.measurement_status == "COMPLETE"


@pytest.mark.parametrize("inventory_source", tuple(MODEL_SPECS), indirect=True)
def test_inventory_preserves_labeled_statistics_with_one_relation_scan(
    inventory_source, record_property,
) -> None:
    spec, client, seed = inventory_source
    seed(
        *[{spec.temporal_column: _at(ORIGIN + timedelta(days=i // 2), 0)} for i in range(11)],
        *[{spec.label_column: None} for _ in range(3)],
        {"is_training_eligible": False},
        {"is_training_eligible": False, spec.label_column: None},
        {"is_training_eligible": None},
        {"is_training_eligible": None, spec.label_column: None},
        {"view_name": "other_view"},
        {"view_version": "other-version"},
    )
    inventory = PostgresModelReadySource(client).inventory(spec)
    assert len(client.stats_calls) == 1
    sql, params = client.stats_calls[0]
    assert params == (spec.relation.split(".")[1], spec.expected_view_version)
    assert inventory.ready
    assert inventory.total_row_count == 18
    assert inventory.eligible_row_count == 14
    assert inventory.eligible_unlabeled_row_count == 3
    assert inventory.ineligible_row_count == inventory.unknown_eligibility_row_count == 2
    assert inventory.labeled_row_count == 11
    assert (inventory.train_row_count, inventory.validation_row_count, inventory.test_row_count) == (7, 2, 2)
    assert inventory.tenant_count == (2 if "tenant_id" in spec.required_columns else 0)
    assert inventory.source_snapshot_count == 12
    assert inventory.temporal_min == _at(ORIGIN, 0).isoformat()
    assert inventory.temporal_max == _at(ORIGIN + timedelta(days=5), 0).isoformat()

    # Pre-change SQL is a test-only compatibility/plan oracle, never a second
    # product query path. EXPLAIN ANALYZE uses only this scratch database.
    tenant = "tenant_id" if "tenant_id" in spec.required_columns else "NULL::text AS tenant_id"
    legacy_sql = (
        f"WITH eligible AS ("
        f"SELECT {spec.temporal_column} AS observed_at, {tenant}, "
        f"source_snapshot_ids, ntile(5) OVER (ORDER BY {spec.temporal_column}, entity_id) AS temporal_fifth "
        f"FROM {spec.relation} WHERE view_name = ? AND view_version = ? "
        f"AND is_training_eligible = true AND {spec.label_column} IS NOT NULL"
        f"), source_ids AS (SELECT DISTINCT unnest(source_snapshot_ids) AS source_snapshot_id FROM eligible) "
        f"SELECT (SELECT count(*) FROM {spec.relation} WHERE view_name = ? AND view_version = ? "
        f"AND is_training_eligible = true) AS eligible_count, count(*) AS labeled_count, "
        f"count(*) FILTER (WHERE temporal_fifth <= 3) AS train_count, "
        f"count(*) FILTER (WHERE temporal_fifth = 4) AS validation_count, "
        f"count(*) FILTER (WHERE temporal_fifth = 5) AS test_count, "
        f"count(DISTINCT tenant_id) AS tenant_count, "
        f"(SELECT count(*) FROM source_ids) AS source_snapshot_count, "
        f"min(observed_at) AS temporal_min, max(observed_at) AS temporal_max FROM eligible"
    )
    legacy_params = (*params, *params)
    legacy = client.query_one(legacy_sql, legacy_params)
    assert legacy == {
        "eligible_count": inventory.eligible_row_count,
        "labeled_count": inventory.labeled_row_count,
        "train_count": inventory.train_row_count,
        "validation_count": inventory.validation_row_count,
        "test_count": inventory.test_row_count,
        "tenant_count": inventory.tenant_count,
        "source_snapshot_count": inventory.source_snapshot_count,
        "temporal_min": _at(ORIGIN, 0),
        "temporal_max": _at(ORIGIN + timedelta(days=5), 0),
    }

    def nodes(plan):
        yield plan
        for child in plan.get("Plans", []):
            yield from nodes(child)

    evidence = {}
    for name, statement, bindings, expected_scans in (
        ("legacy", legacy_sql, legacy_params, 2), ("scoped", sql, params, 1),
    ):
        explained = client.query_one(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON, TIMING OFF) " + statement, bindings,
        )["QUERY PLAN"][0]
        scans = [node for node in nodes(explained["Plan"])
                 if node.get("Relation Name") == spec.relation.split(".")[1]]
        assert len(scans) == expected_scans
        assert all(node["Actual Loops"] == 1 for node in scans)
        evidence[name] = {"relation_scans": len(scans), "explain": explained}
    record_property("inventory_query_plans", json.dumps(evidence))


@pytest.mark.parametrize(("change", "reason"), (
    ("DROP TABLE model_ready.view_contracts", "MODEL_READY_CONTRACT_REGISTRY_MISSING"),
    ("DELETE FROM model_ready.view_contracts", "MODEL_READY_CONTRACT_NOT_REGISTERED"),
    ("UPDATE model_ready.view_contracts SET view_version = 'other'", "MODEL_READY_CONTRACT_VERSION_MISMATCH"),
    ("UPDATE model_ready.view_contracts SET installer_sha256 = NULL", "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING"),
    ("UPDATE model_ready.view_contracts SET contract_state = 'BLOCKED'", "MODEL_READY_CONTRACT_BLOCKED"),
    ("UPDATE model_ready.view_contracts SET training_enabled = false", "MODEL_READY_CONTRACT_BLOCKED"),
    ("UPDATE model_ready.view_contracts SET blocked_reason = 'UPSTREAM_NOT_ADMITTED'", "UPSTREAM_NOT_ADMITTED"),
    ("DROP TABLE {relation}", "MODEL_READY_RELATION_MISSING"),
    ("ALTER TABLE {relation} DROP COLUMN {label}", "MODEL_READY_COLUMNS_MISSING"),
))
def test_inventory_unqueried_denominator_is_unknown_not_zero(inventory_source, change, reason) -> None:
    spec, client, seed = inventory_source
    seed({})
    client.execute(change.format(relation=spec.relation, label=spec.label_column))
    inventory = PostgresModelReadySource(client).inventory(spec)
    assert inventory.blocked_reason == reason
    assert not inventory.ready
    assert inventory.eligible_row_count == inventory.labeled_row_count == 0  # Legacy contract.
    for field in ("total_row_count", "ineligible_row_count", "unknown_eligibility_row_count",
                  "eligible_unlabeled_row_count", "exclusion_reason_counts"):
        assert inventory.to_dict()[field] is None
    assert client.stats_calls == []


def test_exclusion_codes_are_exactly_those_the_installed_views_state() -> None:
    cases = re.findall(
        r"\bCASE\b((?:(?!\bCASE\b).)*?)\bEND AS exclusion_reason\b", MODEL_READY_SQL, re.DOTALL
    )
    assert len(cases) == MODEL_READY_SQL.count("AS exclusion_reason") == 4
    assert set(EXCLUSION_REASON_CODES) == {
        code for case in cases for code in re.findall(r"\bTHEN\s+'([^']*)'", case)
    }


@pytest.mark.parametrize("inventory_source", tuple(MODEL_SPECS), indirect=True)
def test_inventory_counts_only_fixed_exclusion_codes_without_echoing_other_text(
    inventory_source,
) -> None:
    spec, client, seed = inventory_source
    source = PostgresModelReadySource(client)
    seed({})
    before = source.inventory(spec).to_dict()
    assert before["exclusion_reason_counts"] is None

    client.execute(f"ALTER TABLE {spec.relation} ADD COLUMN exclusion_reason text")
    measured_none = source.inventory(spec).to_dict()
    assert measured_none["exclusion_reason_counts"] == {}
    # Reading the reasons changes no other fact, readiness included.
    new = {"exclusion_reason_counts", "available_columns"}
    assert {k: v for k, v in measured_none.items() if k not in new} == {
        k: v for k, v in before.items() if k not in new
    }

    private = (
        "tenant-secret-name", "store-secret-name", "owner@example.invalid",
        "LABEL_NOT_MATURE owner@example.invalid", "label_not_mature", "OTHER_REASON",
        "REASON_NOT_STATED", "",
    )
    no, unknown = {"is_training_eligible": False}, {"is_training_eligible": None}
    seed(
        # An eligible row is not an exclusion, whatever text it carries.
        {"exclusion_reason": "LABEL_NOT_MATURE"},
        {"exclusion_reason": private[2]},
        {**no, "exclusion_reason": "LABEL_NOT_MATURE"},
        {**unknown, "exclusion_reason": "LABEL_NOT_MATURE"},
        {**no, "exclusion_reason": "OPENED_ON_MISSING", spec.label_column: None},
        {**no, "exclusion_reason": None},
        {**unknown, "exclusion_reason": None},
        {**unknown, "exclusion_reason": None},
        *({**no, "exclusion_reason": text} for text in private),
        {**no, "exclusion_reason": "GEO_IDENTITY_MISSING", "view_version": "other-version"},
        {**no, "exclusion_reason": "GEO_IDENTITY_MISSING", "view_name": "other_view"},
    )
    client.stats_calls.clear()
    item = source.inventory(spec).to_dict()
    assert len(client.stats_calls) == 1
    assert item["exclusion_reason_counts"] == {
        "LABEL_NOT_MATURE": 2,
        "OPENED_ON_MISSING": 1,
        "OTHER_REASON": len(private),
        "REASON_NOT_STATED": 3,
    }
    assert sum(item["exclusion_reason_counts"].values()) == (
        item["ineligible_row_count"] + item["unknown_eligibility_row_count"]
    )
    assert item["measurement_status"] == "COMPLETE" and item["ready"] is True
    printed = json.dumps(item)
    for text in ("secret-name", "example.invalid", "tenant-0", "entity-0", "label_not_mature"):
        assert text not in printed

    # The reasons come from the one materialized scan that every other count uses.
    sql, params = client.stats_calls[0]
    plan = client.query_one("EXPLAIN (FORMAT JSON) " + sql, params)["QUERY PLAN"]
    assert json.dumps(plan).count(f'"Relation Name": "{spec.relation.split(".")[1]}"') == 1


def _install_minimal_authoritative_schema(connection) -> None:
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
            content_sha256 TEXT NOT NULL DEFAULT repeat('0', 64),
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


def _insert_run(
    connection,
    *,
    name: str,
    source_kind: str,
    partition_key: str,
    finished_at: datetime | None,
    status: str = "SUCCEEDED",
    processed_count: int = 0,
    valid_loaded: int = 0,
    quarantined_count: int = 0,
    reconciled: bool = True,
    partition_complete: bool = True,
    resumed_from: str | None = None,
    final_cursor: str | None = None,
    started_at: datetime | None = None,
    window: BackfillWindow | None = None,
    legacy_window: bool = False,
) -> UUID:
    # The existing daily fixtures represent the scheduled full UTC-day caller.
    # Backfills must supply their actual window, not infer it from a lossy key.
    # legacy_window deliberately represents pre-column metadata, left NULL.
    if source_kind == "orders" and window is None and not legacy_window and "__" not in partition_key:
        day = date.fromisoformat(partition_key)
        window = BackfillWindow(_at(day, 0), _at(day + timedelta(days=1), 0), partition_key)
    run_id = _id(f"run:{name}")
    connection.execute(
        """
        INSERT INTO data_plane.ingestion_runs (
            run_id, source_kind, partition_key, status,
            processed_count, valid_loaded, quarantined_count,
            reconciled, partition_complete, resumed_from, final_cursor, started_at, finished_at,
            window_start, window_end
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            run_id,
            source_kind,
            partition_key,
            status,
            processed_count,
            valid_loaded,
            quarantined_count,
            reconciled,
            partition_complete,
            resumed_from,
            final_cursor,
            started_at or finished_at or _at(ORIGIN, 0),
            finished_at,
            None if window is None else window.start,
            None if window is None else window.end,
        ),
    )
    return run_id


def _insert_lineage(
    connection,
    *,
    name: str,
    run_id: UUID,
    tenant_id: UUID,
    table: str,
    entity_id: UUID,
    projected_at: datetime,
) -> None:
    # Lineage carries the source identity of the run that projected it; the
    # snapshot name doubles as the source record id.
    connection.execute(
        """
        INSERT INTO data_plane.canonical_lineage (
            source_snapshot_id, source_kind, source_id, run_id, tenant_id,
            canonical_table, canonical_id, projected_at
        ) VALUES (
            %s,
            (SELECT source_kind FROM data_plane.ingestion_runs WHERE run_id = %s),
            %s, %s, %s, %s, %s, %s
        )
        """,
        (
            _id(f"snapshot:{name}"),
            run_id,
            name,
            run_id,
            tenant_id,
            table,
            entity_id,
            projected_at,
        ),
    )


def _insert_store(
    connection,
    *,
    tenant: str,
    store: str,
    opened_on: date | None,
    h3_index: str = H3_INDEX,
) -> tuple[UUID, UUID, UUID]:
    tenant_id = _id(f"tenant:{tenant}")
    store_id = _id(f"store:{tenant}:{store}")
    address_id = _id(f"address:{tenant}:{store}")
    connection.execute(
        """
        INSERT INTO core.address_locations (
            address_id, city, district, latitude, longitude,
            geocode_confidence, h3_res_9
        ) VALUES (%s, 'Taipei', 'Xinyi', 25.033, 121.565, 0.98, %s)
        """,
        (address_id, h3_index),
    )
    connection.execute(
        """
        INSERT INTO core.stores (
            store_id, tenant_id, store_format_code, opened_on, address_id
        ) VALUES (%s, %s, 'STANDARD', %s, %s)
        """,
        (store_id, tenant_id, opened_on, address_id),
    )
    identity_run = _insert_run(
        connection,
        name=f"identity:{tenant}:{store}",
        source_kind="place",
        partition_key="2024-01-01",
        finished_at=_at(date(2024, 1, 1), 12),
    )
    _insert_lineage(
        connection,
        name=f"{tenant}:{store}:core.stores",
        run_id=identity_run,
        tenant_id=tenant_id,
        table="core.stores",
        entity_id=store_id,
        projected_at=_at(date(2024, 1, 1), 11),
    )
    _insert_geography(
        connection,
        tenant_id=tenant_id,
        store_id=store_id,
        name=f"{tenant}:{store}:initial",
        run_id=identity_run,
        h3_index=h3_index,
        valid_from=_at(date(2024, 1, 1), 8),
        observed_at=_at(date(2024, 1, 1), 10),
    )
    return tenant_id, store_id, address_id


def _insert_geography(
    connection,
    *,
    tenant_id: UUID,
    store_id: UUID,
    name: str,
    run_id: UUID,
    h3_index: str,
    valid_from: datetime,
    observed_at: datetime,
) -> UUID:
    snapshot_id = _id(f"geography:{name}")
    connection.execute(
        """
        INSERT INTO data_plane.place_geography (
            source_snapshot_id, source_id, tenant_id, store_id,
            city, district, latitude, longitude, geocode_confidence,
            h3_res_9, run_id, valid_from, observed_at
        ) VALUES (
            %s, %s, %s, %s, 'Taipei', 'Xinyi', 25.033, 121.565,
            0.98, %s, %s, %s, %s
        )
        ON CONFLICT (source_snapshot_id) DO NOTHING
        """,
        (
            snapshot_id,
            name,
            tenant_id,
            store_id,
            h3_index,
            run_id,
            valid_from,
            observed_at,
        ),
    )
    return snapshot_id


def _insert_transaction(
    connection,
    *,
    tenant_id: UUID,
    store_id: UUID,
    name: str,
    event_time: datetime,
    amount: float,
    daily_runs: dict[date, UUID],
) -> UUID:
    transaction_id = _id(f"transaction:{name}")
    observation_time = event_time + timedelta(hours=1)
    ingested_at = event_time + timedelta(hours=2)
    connection.execute(
        """
        INSERT INTO core.transactions (
            transaction_id, store_id, event_time, observation_time,
            ingested_at, net_amount, currency, transaction_status
        ) VALUES (%s, %s, %s, %s, %s, %s, 'TWD', 'succeeded')
        """,
        (
            transaction_id,
            store_id,
            event_time,
            observation_time,
            ingested_at,
            amount,
        ),
    )
    connection.execute(
        """
        INSERT INTO data_plane.transaction_authority (
            transaction_id, source_kind, source_snapshot_id
        ) VALUES (%s, 'orders', %s)
        """,
        (transaction_id, _id(f"snapshot:{name}")),
    )
    _insert_lineage(
        connection,
        name=name,
        run_id=daily_runs[event_time.date()],
        tenant_id=tenant_id,
        table="core.transactions",
        entity_id=transaction_id,
        projected_at=event_time + timedelta(hours=3),
    )
    return transaction_id


def _seed_point_in_time_history(
    connection,
) -> tuple[UUID, UUID, UUID, UUID, dict[date, UUID]]:
    daily_runs: dict[date, UUID] = {}
    first_day = ORIGIN - timedelta(days=91)
    for offset in range(181):
        day = first_day + timedelta(days=offset)
        # This is the date-only geographic v2 history fixture. Its simulated
        # 23:00 receipt is not a completed, physically bounded UTC read.
        daily_runs[day] = _insert_run(
            connection,
            name=f"orders:{day.isoformat()}",
            source_kind="orders",
            partition_key=day.isoformat(),
            finished_at=_at(day, 23),
            legacy_window=True,
        )

    tenant_a, prior_a, _ = _insert_store(
        connection,
        tenant="a",
        store="prior",
        opened_on=date(2024, 1, 1),
    )
    _, target_a, _ = _insert_store(
        connection,
        tenant="a",
        store="target",
        opened_on=ORIGIN,
    )
    _insert_transaction(
        connection,
        tenant_id=tenant_a,
        store_id=prior_a,
        name="a-prior",
        event_time=_at(date(2025, 3, 1), 10),
        amount=300.0,
        daily_runs=daily_runs,
    )
    _insert_transaction(
        connection,
        tenant_id=tenant_a,
        store_id=target_a,
        name="a-label",
        event_time=_at(date(2025, 4, 15), 10),
        amount=900.0,
        daily_runs=daily_runs,
    )

    tenant_b, prior_b, _ = _insert_store(
        connection,
        tenant="b",
        store="prior",
        opened_on=date(2024, 1, 1),
    )
    _, target_b, _ = _insert_store(
        connection,
        tenant="b",
        store="target",
        opened_on=ORIGIN,
    )
    _insert_transaction(
        connection,
        tenant_id=tenant_b,
        store_id=prior_b,
        name="b-prior",
        event_time=_at(date(2025, 3, 1), 10),
        amount=100_000.0,
        daily_runs=daily_runs,
    )
    _insert_transaction(
        connection,
        tenant_id=tenant_b,
        store_id=target_b,
        name="b-label",
        event_time=_at(date(2025, 4, 15), 10),
        amount=200_000.0,
        daily_runs=daily_runs,
    )

    tenant_c, prior_c, _ = _insert_store(
        connection,
        tenant="c",
        store="prior",
        opened_on=date(2024, 1, 1),
    )
    _, target_c, _ = _insert_store(
        connection,
        tenant="c",
        store="target",
        opened_on=ORIGIN,
    )
    _insert_transaction(
        connection,
        tenant_id=tenant_c,
        store_id=prior_c,
        name="c-prior",
        event_time=_at(date(2025, 3, 1), 10),
        amount=500.0,
        daily_runs=daily_runs,
    )

    future_geo_run = _insert_run(
        connection,
        name="place:a:future-move",
        source_kind="place",
        partition_key="2025-05-01",
        finished_at=_at(date(2025, 5, 1), 12),
    )
    _insert_geography(
        connection,
        tenant_id=tenant_a,
        store_id=prior_a,
        name="a:prior:future-move",
        run_id=future_geo_run,
        h3_index=FUTURE_H3_INDEX,
        valid_from=_at(date(2025, 5, 1), 8),
        observed_at=_at(date(2025, 5, 1), 10),
    )
    connection.execute(
        """
        UPDATE core.address_locations
        SET h3_res_9 = %s
        WHERE address_id = (
            SELECT address_id FROM core.stores WHERE store_id = %s
        )
        """,
        (FUTURE_H3_INDEX, prior_a),
    )
    return tenant_a, target_a, tenant_c, target_c, daily_runs


def _rows_as_dicts(connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, params)
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _prepare_train_reload(
    model_key: str,
    rows: list[dict[str, Any]],
):
    spec = MODEL_SPECS[model_key]
    loaded_rows = LoadedModelReadyRows(
        rows=tuple(rows),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            max(2, len(rows)),
        ),
        query_sha256=model_key[0] * 64,
        as_of_time=datetime(2026, 1, 1, tzinfo=UTC),
    )
    prepared = prepare_model_rows(spec, loaded_rows)
    features = [row.mapping["features"] for row in prepared]
    labels = [float(row.mapping["labels"][spec.label_name]) for row in prepared]
    trained = train_oss_estimator(
        algorithm=spec.algorithm,
        feature_rows=features,
        labels=labels,
        feature_names=spec.feature_columns,
    )
    artifact = trained.estimator.to_artifact_bytes()
    reloaded = load_estimator_artifact(artifact)
    before = trained.estimator.predict(features)
    after = reloaded.predict(features)
    assert after == pytest.approx(before)
    return spec, prepared, reloaded, after


def test_postgresql_views_compute_real_causal_labels_and_isolate_tenants(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is not None:
                return MODEL_SCORING_NOW
            return MODEL_SCORING_NOW.replace(tzinfo=None)

    # The point-in-time fixture intentionally models a completed historical
    # training horizon. Bind the runtime freshness check to that scenario's
    # clock so the test remains deterministic while production keeps its
    # strict 90-day maximum feature age.
    monkeypatch.setattr("modules.sitescore.domain.scoring.datetime", _FixedDateTime)

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_a, target_a, tenant_c, target_c, daily_runs = _seed_point_in_time_history(connection)
        prerequisite_cursor = connection.execute(ELIGIBILITY_PREREQUISITE_SQL)
        prerequisite_columns = [column.name for column in prerequisite_cursor.description]
        prerequisite_counts = dict(
            zip(
                prerequisite_columns,
                prerequisite_cursor.fetchone(),
                strict=True,
            )
        )
        assert prerequisite_counts["total_store_rows"] == 6
        assert prerequisite_counts["stores_missing_opened_on"] == 0
        assert prerequisite_counts["sitescore_anchor_prerequisite_rows"] == 6
        assert prerequisite_counts["heatzone_cell_prerequisite_rows"] == 4
        assert prerequisite_counts["successful_twd_transaction_rows"] == 5
        connection.execute(MODEL_READY_SQL)

        sitescore = connection.execute(
            """
            SELECT *
            FROM model_ready.candidate_site_view
            WHERE tenant_id = %s AND store_id = %s
            """,
            (tenant_a, target_a),
        ).fetchone()
        assert sitescore is not None
        columns = [
            column.name
            for column in connection.execute(
                "SELECT * FROM model_ready.candidate_site_view LIMIT 0"
            ).description
        ]
        site = dict(zip(columns, sitescore, strict=True))
        assert site["prior_90d_cell_net_revenue"] == pytest.approx(300.0)
        assert site["realized_90d_net_revenue"] == pytest.approx(900.0)
        assert site["prior_90d_cell_transaction_count"] == 1
        assert site["label_horizon_days"] == 90
        assert site["feature_cutoff_time"] == _at(ORIGIN, 0)
        assert site["label_maturity_time"] >= _at(ORIGIN + timedelta(days=90), 0)
        assert (
            site["feature_snapshot_time"]
            < site["prediction_origin_time"]
            < site["label_maturity_time"]
        )
        for provenance_column in (
            "feature_identity_available_at",
            "feature_transaction_available_at",
            "feature_partition_available_at",
        ):
            assert site[provenance_column] < site["prediction_origin_time"]
        assert site["is_training_eligible"] is True
        assert site["exclusion_reason"] is None
        assert site["source_snapshot_ids"]
        assert site["h3_index"] == H3_INDEX

        heat = connection.execute(
            """
            SELECT *
            FROM model_ready.heatzone_training_view
            WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s
            """,
            (tenant_a, H3_INDEX, ORIGIN),
        ).fetchone()
        assert heat is not None
        columns = [
            column.name
            for column in connection.execute(
                "SELECT * FROM model_ready.heatzone_training_view LIMIT 0"
            ).description
        ]
        zone = dict(zip(columns, heat, strict=True))
        assert zone["prior_90d_cell_net_revenue"] == pytest.approx(300.0)
        assert zone["realized_28d_cell_net_revenue"] == pytest.approx(900.0)
        assert zone["prior_opened_store_count"] == 1
        assert zone["label_horizon_days"] == 28
        assert zone["feature_cutoff_time"] == _at(ORIGIN, 0)
        assert zone["label_maturity_time"] >= _at(ORIGIN + timedelta(days=28), 0)
        assert (
            zone["feature_snapshot_time"]
            < zone["prediction_origin_time"]
            < zone["label_maturity_time"]
        )
        for provenance_column in (
            "feature_identity_available_at",
            "feature_transaction_available_at",
            "feature_partition_available_at",
        ):
            assert zone[provenance_column] < zone["prediction_origin_time"]
        assert zone["is_training_eligible"] is True
        assert zone["exclusion_reason"] is None
        assert zone["source_snapshot_ids"]

        zero_site = connection.execute(
            """
            SELECT realized_90d_net_revenue, label_transaction_count,
                   is_training_eligible, exclusion_reason
            FROM model_ready.candidate_site_view
            WHERE tenant_id = %s AND store_id = %s
            """,
            (tenant_c, target_c),
        ).fetchone()
        assert zero_site == (0.0, 0, True, None)

        zero_zone = connection.execute(
            """
            SELECT realized_28d_cell_net_revenue, label_transaction_count,
                   is_training_eligible, exclusion_reason
            FROM model_ready.heatzone_training_view
            WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s
            """,
            (tenant_c, H3_INDEX, ORIGIN),
        ).fetchone()
        assert zero_zone == (0.0, 0, True, None)

        contracts = dict(
            connection.execute(
                """
                SELECT relation_name, contract_state
                FROM model_ready.view_contracts
                WHERE relation_name IN (
                    'model_ready.candidate_site_view',
                    'model_ready.heatzone_training_view'
                )
                """
            ).fetchall()
        )
        assert contracts == {
            "model_ready.candidate_site_view": "ACTIVE",
            "model_ready.heatzone_training_view": "ACTIVE",
        }

        sitescore_rows = _rows_as_dicts(
            connection,
            """
            SELECT *
            FROM model_ready.candidate_site_view
            WHERE opened_on = %s AND is_training_eligible
            ORDER BY tenant_id
            """,
            (ORIGIN,),
        )
        site_spec, site_prepared, site_estimator, site_predictions = _prepare_train_reload(
            "sitescore", sitescore_rows
        )
        site_runtime_rows = [
            to_sitescore_model_row(
                {
                    **source,
                    "candidate_site_id": str(source["store_id"]),
                }
            )
            for source in sitescore_rows
        ]
        assert site_estimator.predict(site_runtime_rows) == pytest.approx(site_predictions)
        site_reports = score_sites_from_model_predictions(
            [
                {
                    **source,
                    "candidate_site_id": str(source["store_id"]),
                }
                for source in sitescore_rows
            ],
            [
                RevenuePredictionBand(
                    p10=max(0.0, value * 0.9),
                    p50=max(0.0, value),
                    p90=max(0.0, value * 1.1),
                )
                for value in site_predictions
            ],
            model_version="sitescore:pg-e2e",
            output_transform=site_spec.output_transform,
        )
        assert len(site_prepared) == len(site_reports) == 3
        assert site_reports[0].m12.p50 == pytest.approx(
            max(0.0, site_predictions[0]) * 30.4375 / 90.0,
            abs=0.01,
        )

        heatzone_rows = _rows_as_dicts(
            connection,
            """
            SELECT *
            FROM model_ready.heatzone_training_view
            WHERE origin_date = %s AND is_training_eligible
            ORDER BY tenant_id
            """,
            (ORIGIN,),
        )
        heat_spec, heat_prepared, heat_estimator, heat_predictions = _prepare_train_reload(
            "heatzone", heatzone_rows
        )
        heat_runtime_rows = [to_heatzone_model_row(source) for source in heatzone_rows]
        assert heat_estimator.predict(heat_runtime_rows) == pytest.approx(heat_predictions)
        heat_reports = score_heatzones_from_model_predictions(
            heatzone_rows,
            heat_predictions,
            model_version="heatzone:pg-e2e",
            output_transform=heat_spec.output_transform,
        )
        assert len(heat_prepared) == len(heat_reports) == 3
        assert all(0.0 <= report.score <= 100.0 for report in heat_reports)
        assert {report.model_version for report in heat_reports} == {"heatzone:pg-e2e"}

        incomplete_day = ORIGIN + timedelta(days=2)
        connection.execute(
            """
            UPDATE data_plane.ingestion_runs
            SET partition_complete = FALSE
            WHERE run_id = %s
            """,
            (daily_runs[incomplete_day],),
        )
        _insert_run(
            connection,
            name="trade-does-not-fill-orders-coverage",
            source_kind="trade",
            partition_key=incomplete_day.isoformat(),
            finished_at=_at(incomplete_day, 23),
        )
        assert connection.execute(
            """
            SELECT is_training_eligible, exclusion_reason
            FROM model_ready.candidate_site_view
            WHERE tenant_id = %s AND store_id = %s
            """,
            (tenant_a, target_a),
        ).fetchone() == (
            False,
            "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE",
        )

        for invalid_update in (
            "UPDATE data_plane.ingestion_runs SET partition_complete = FALSE WHERE run_id = %s",
            "UPDATE data_plane.ingestion_runs SET reconciled = FALSE WHERE run_id = %s",
            "UPDATE data_plane.ingestion_runs "
            "SET processed_count = 1, valid_loaded = 0 WHERE run_id = %s",
            "UPDATE data_plane.ingestion_runs SET quarantined_count = 1 WHERE run_id = %s",
        ):
            connection.execute(
                """
                UPDATE data_plane.ingestion_runs
                SET partition_complete = TRUE,
                    reconciled = TRUE,
                    processed_count = 0,
                    valid_loaded = 0,
                    quarantined_count = 0
                WHERE run_id = %s
                """,
                (daily_runs[incomplete_day],),
            )
            connection.execute(
                invalid_update,
                (daily_runs[incomplete_day],),
            )
            eligible, exclusion = connection.execute(
                """
                SELECT is_training_eligible, exclusion_reason
                FROM model_ready.candidate_site_view
                WHERE tenant_id = %s AND store_id = %s
                """,
                (tenant_a, target_a),
            ).fetchone()
            assert eligible is False
            assert exclusion == "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE"


FORECAST_FIRST_DAY = date(2025, 6, 1)
FORECAST_TARGET_DAY = FORECAST_FIRST_DAY + timedelta(days=28)
FORECAST_PRIOR_DAY = FORECAST_FIRST_DAY + timedelta(days=20)


def _seed_forecast_history(connection) -> tuple[UUID, UUID, dict[date, UUID]]:
    """One store with 29 contiguous order days, each loaded and EOF-proven by
    its own daily partition run, so the last day has a full 28-day history."""
    tenant_id, store_id, _ = _insert_store(
        connection,
        tenant="forecast",
        store="store",
        opened_on=date(2024, 1, 1),
    )
    daily_runs: dict[date, UUID] = {}
    for offset in range(29):
        day = FORECAST_FIRST_DAY + timedelta(days=offset)
        closed_at = _at(day + timedelta(days=1), 0)
        daily_runs[day] = _insert_run(
            connection,
            name=f"forecast-orders:{day.isoformat()}",
            source_kind="orders",
            partition_key=day.isoformat(),
            started_at=closed_at,
            finished_at=closed_at + timedelta(minutes=2),
            processed_count=1,
            valid_loaded=1,
            final_cursor=f"forecast-cursor:{day.isoformat()}",
        )
        _insert_transaction(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            name=f"forecast:{day.isoformat()}",
            event_time=_at(day, 10),
            amount=100.0 + offset,
            daily_runs=daily_runs,
        )
    return tenant_id, store_id, daily_runs


def _forecast_rows(connection, tenant_id: UUID, store_id: UUID) -> dict[date, dict[str, Any]]:
    rows = _rows_as_dicts(
        connection,
        """
        SELECT date, is_training_eligible, exclusion_reason, daily_net_revenue,
               label_maturity_time, feature_snapshot_time, prediction_origin_time,
               source_snapshot_ids
        FROM model_ready.forecast_training_view
        WHERE tenant_id = %s AND store_id = %s
        ORDER BY date
        """,
        (tenant_id, store_id),
    )
    return {row["date"]: row for row in rows}


def _forecast_target(connection, tenant_id: UUID, store_id: UUID) -> tuple[bool, str | None]:
    row = _forecast_rows(connection, tenant_id, store_id)[FORECAST_TARGET_DAY]
    return row["is_training_eligible"], row["exclusion_reason"]


def _set_run(connection, run_id: UUID, assignment: str) -> None:
    connection.execute(
        f"UPDATE data_plane.ingestion_runs SET {assignment} WHERE run_id = %s",  # nosec B608
        (run_id,),
    )


def _replace_utc_order_day_with_taipei_left(connection, day: date, run_id: UUID) -> None:
    start = _at(day - timedelta(days=1), 16)
    end = _at(day, 16)
    connection.execute(
        "UPDATE data_plane.ingestion_runs SET partition_key = %s, window_start = %s, "
        "window_end = %s, started_at = %s, finished_at = %s WHERE run_id = %s",
        (f"{day}@Asia/Taipei", start, end, end, end + timedelta(hours=1), run_id),
    )


def _insert_taipei_right(connection, day: date, finished_at: datetime) -> UUID:
    next_day = day + timedelta(days=1)
    key = f"{next_day}@Asia/Taipei"
    start = _at(day, 16)
    end = _at(next_day, 16)
    return _insert_run(
        connection, name=f"taipei-right:{day}", source_kind="orders", partition_key=key,
        window=BackfillWindow(start, end, key), started_at=end, finished_at=finished_at,
    )


def test_postgresql_forecast_store_days_require_exact_taipei_eof_and_actual_readiness(
    intake_blank_db,
) -> None:
    day = FORECAST_TARGET_DAY
    next_day = day + timedelta(days=1)
    start = _at(day - timedelta(days=1), 16)
    end = _at(day, 16)
    cutoff = _at(next_day, 0)
    finished_at = end + timedelta(hours=2)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _ = _insert_store(
            connection, tenant="taipei", store="revenue", opened_on=date(2024, 1, 1),
        )
        _, empty_store_id, _ = _insert_store(
            connection, tenant="taipei", store="empty", opened_on=date(2024, 1, 1),
        )
        other_tenant_id, other_store_id, _ = _insert_store(
            connection, tenant="other", store="revenue", opened_on=date(2024, 1, 1),
        )
        key = f"{day}@Asia/Taipei"
        run = _insert_run(
            connection, name="taipei-store-day", source_kind="orders", partition_key=key,
            window=BackfillWindow(start, end, key), started_at=end, finished_at=finished_at,
            processed_count=6, valid_loaded=6,
        )
        next_run = _insert_taipei_right(connection, day, cutoff + timedelta(hours=17))
        _set_run(connection, next_run, "processed_count = 1, valid_loaded = 1")
        runs = {start.date(): run, day: run}
        for tenant, store, instant, amount, name, source in (
            (tenant_id, store_id, start, 10, "start-at-midnight", runs),
            (tenant_id, store_id, end - timedelta(hours=1), 20, "before-midnight", runs),
            (tenant_id, store_id, end, 100, "next-day-at-midnight", {day: next_run}),
            (other_tenant_id, other_store_id, start, 500, "other-tenant", runs),
            (tenant_id, empty_store_id, start, 99, "non-revenue-only", runs),
            (tenant_id, store_id, start, 999, "voided-with-lineage", runs),
        ):
            _insert_transaction(
                connection, tenant_id=tenant, store_id=store, name=name,
                event_time=instant, amount=amount, daily_runs=source,
            )
        _insert_lineage(
            connection, name="before-midnight-correction", run_id=run, tenant_id=tenant_id,
            table="core.transactions", entity_id=_id("transaction:before-midnight"),
            projected_at=finished_at,
        )
        connection.execute(
            """
            UPDATE core.transactions SET transaction_status = 'voided'
            WHERE store_id = %s OR transaction_id = %s
            """,
            (empty_store_id, _id("transaction:voided-with-lineage")),
        )
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def eligible_at(latest: datetime, tenant: UUID = tenant_id, store: UUID = store_id):
            return _rows_as_dicts(
                connection,
                """
                SELECT business_date, window_start, window_end, orders_ready_at,
                       daily_net_revenue, transaction_count, source_snapshot_ids
                FROM model_ready.forecast_store_days
                WHERE calendar_timezone = 'Asia/Taipei' AND tenant_id = %s AND store_id = %s
                  AND business_date >= %s AND business_date < %s AND orders_ready_at < %s
                """,
                (tenant, store, day, next_day, latest),
            )

        (actual,) = eligible_at(cutoff)
        assert actual == {
            "business_date": day,
            "window_start": start,
            "window_end": end,
            "orders_ready_at": finished_at,
            "daily_net_revenue": 30.0,
            "transaction_count": 2,
            "source_snapshot_ids": sorted(
                str(_id(f"snapshot:{name}"))
                for name in (
                    "start-at-midnight", "before-midnight",
                    "before-midnight-correction", "voided-with-lineage",
                )
            ),
        }
        assert eligible_at(finished_at) == []
        assert eligible_at(cutoff, other_tenant_id, store_id) == []
        assert eligible_at(cutoff, tenant_id, empty_store_id) == []
        (other,) = eligible_at(cutoff, other_tenant_id, other_store_id)
        assert other["daily_net_revenue"] == 500.0

        with connection.transaction(force_rollback=True):
            _set_run(connection, run, "started_at = window_end - interval '1 microsecond'")
            assert eligible_at(cutoff) == []
        with connection.transaction(force_rollback=True):
            _set_run(connection, run, "window_start = window_start + interval '1 microsecond'")
            assert eligible_at(cutoff) == []
        with connection.transaction(force_rollback=True):
            _set_run(connection, run, "finished_at = window_end + interval '9 hours'")
            assert eligible_at(cutoff) == []
        with connection.transaction(force_rollback=True):
            _insert_quarantine(
                connection, name="taipei-order-update", source_id="before-midnight",
                run_id=next_run, partition_key=f"{next_day}@Asia/Taipei",
                quarantined_at=cutoff + timedelta(hours=17),
            )
            assert eligible_at(cutoff) == []
        with connection.transaction(force_rollback=True):
            connection.execute(
                """
                DELETE FROM data_plane.canonical_lineage
                WHERE canonical_table = 'core.transactions' AND tenant_id = %s AND run_id = %s
                """,
                (tenant_id, run),
            )
            assert eligible_at(cutoff) == []
            assert connection.execute(
                """
                SELECT source_snapshot_ids, lineage_complete, orders_ready_at,
                       daily_net_revenue, transaction_count
                FROM model_ready.forecast_store_days
                WHERE calendar_timezone = 'Asia/Taipei' AND tenant_id = %s
                  AND store_id = %s AND business_date = %s
                """,
                (tenant_id, store_id, day),
            ).fetchone() == (None, False, None, 30.0, 2)



def test_postgresql_forecast_reference_requires_latest_exact_scoped_snapshots(
    intake_blank_db,
) -> None:
    day = FORECAST_TARGET_DAY
    start, end = _at(day - timedelta(days=1), 16), _at(day, 16)
    cutoff = _at(day + timedelta(days=1), 0)
    place_finished = end + timedelta(hours=2)
    device_finished = end + timedelta(hours=3)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant, store, _ = _insert_store(
            connection, tenant="reference", store="owned", opened_on=date(2024, 1, 1),
        )
        _, sibling, _ = _insert_store(
            connection, tenant="reference", store="sibling", opened_on=date(2024, 1, 1),
        )
        foreign_tenant, _, _ = _insert_store(
            connection, tenant="foreign", store="foreign", opened_on=date(2024, 1, 1),
        )
        place_source = "reference:owned:core.stores"
        place_snapshot = _id(f"snapshot:{place_source}")
        connection.execute(
            "UPDATE core.stores SET source_store_id = %s WHERE store_id = %s",
            (place_source, store),
        )
        old_device = _insert_run(
            connection, name="old-reference-device", source_kind="device",
            partition_key=(day - timedelta(days=1)).isoformat(), finished_at=start,
        )
        machines = {name: _id(f"machine:{name}") for name in ("washer", "dryer")}
        device_snapshots = [_id(f"snapshot:{name}") for name in machines]
        for name, machine_id in machines.items():
            connection.execute(
                "INSERT INTO core.machines (machine_id, store_id, source_machine_id) VALUES (%s, %s, %s)",
                (machine_id, store, name),
            )
            _insert_lineage(
                connection, name=name, run_id=old_device, tenant_id=tenant,
                table="core.machines", entity_id=machine_id, projected_at=start,
            )
            connection.execute(
                """
                UPDATE data_plane.canonical_lineage SET reference_store_id = %s, source_version = 1
                WHERE canonical_table = 'core.machines' AND canonical_id = %s
                """,
                (store, machine_id),
            )

        place_run = _insert_run(
            connection, name="today-place", source_kind="place", partition_key=day.isoformat(),
            started_at=end + timedelta(hours=1), finished_at=place_finished, processed_count=1,
            valid_loaded=1,
        )
        device_run = _insert_run(
            connection, name="today-device", source_kind="device", partition_key=day.isoformat(),
            started_at=place_finished, finished_at=device_finished, processed_count=2,
            valid_loaded=2,
        )
        for run, snapshots in ((place_run, [place_snapshot]), (device_run, device_snapshots)):
            connection.execute(
                """
                UPDATE data_plane.ingestion_runs
                SET reference_snapshot_ids = %s, reference_snapshot_finished_at = finished_at
                WHERE run_id = %s
                """,
                (snapshots, run),
            )
        order_key = f"{day}@Asia/Taipei"
        order_run = _insert_run(
            connection, name="reference-test-order", source_kind="orders", partition_key=order_key,
            window=BackfillWindow(start, end, order_key), started_at=end,
            finished_at=end + timedelta(hours=1), processed_count=1, valid_loaded=1,
        )
        _insert_transaction(
            connection, tenant_id=tenant, store_id=store, name="reference-test-revenue",
            event_time=_at(day, 8), amount=90, daily_runs={day: order_run},
        )
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def admitted(at: datetime = cutoff, for_tenant: UUID = tenant):
            return connection.execute(
                """
                SELECT revenue.daily_net_revenue, refs.place_run_id, refs.device_run_id,
                       refs.reference_ready_at, refs.reference_snapshot_ids
                FROM model_ready.forecast_store_days AS revenue
                INNER JOIN model_ready.forecast_reference_days AS refs
                    USING (tenant_id, store_id, business_date)
                WHERE revenue.calendar_timezone = 'Asia/Taipei'
                  AND revenue.tenant_id = %s AND revenue.store_id = %s AND revenue.business_date = %s
                  AND revenue.orders_ready_at < %s
                  AND refs.reference_ready_at < %s AND %s < refs.reference_effective_until
                """,
                (for_tenant, store, day, at, at, at),
            ).fetchone()

        assert admitted() == (
            90.0, place_run, device_run, device_finished,
            sorted(str(snapshot) for snapshot in [place_snapshot, *device_snapshots]),
        )
        assert admitted(device_finished) is None
        assert admitted(for_tenant=foreign_tenant) is None
        for assignment in (
            "reference_snapshot_ids = NULL",
            "reference_snapshot_ids = reference_snapshot_ids[1:1]",
            "reference_snapshot_finished_at = NULL",
            "finished_at = finished_at + interval '1 microsecond'",
            "resumed_from = 'old-cursor'",
            "quarantined_count = 1",
            "source_database = 'different-source'",
            "partition_key = '2025-01-01'",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, device_run, assignment)
                assert admitted() is None
        with connection.transaction(force_rollback=True):
            _insert_run(
                connection, name="other-day-newer-partial", source_kind="device",
                partition_key="2024-01-01", started_at=device_finished + timedelta(minutes=1),
                finished_at=None, status="RUNNING",
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            _insert_run(
                connection, name="overlapping-unsettled", source_kind="device",
                partition_key="2024-01-01", started_at=place_finished - timedelta(minutes=1),
                finished_at=None, status="RUNNING",
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            # A rolling old begin_run can reopen an old row while retaining
            # its previous finished_at, so RUNNING is unbounded in any case.
            _set_run(connection, old_device, "status = 'RUNNING'")
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET started_at = %s WHERE run_id = %s",
                (end - timedelta(microseconds=1), device_run),
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE core.machines SET store_id = %s WHERE machine_id = %s",
                (sibling, machines["washer"]),
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE core.machines SET updated_at = %s WHERE machine_id = %s",
                (cutoff, machines["washer"]),
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                """
                UPDATE data_plane.canonical_lineage SET reference_store_id = NULL
                WHERE canonical_table = 'core.machines' AND canonical_id = %s
                """,
                (machines["washer"],),
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE core.machines SET effective_to = %s WHERE machine_id = %s",
                (cutoff, machines["washer"]),
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            _insert_quarantine(
                connection, name="device-correction", source_id="washer", run_id=device_run,
                partition_key=day.isoformat(), quarantined_at=cutoff, source_kind="device",
            )
            assert admitted() is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "INSERT INTO data_plane.tombstones (tenant_id, entity_type, entity_id, source_version) "
                "VALUES (%s, 'device', 'washer', 1)",
                (tenant,),
            )
            assert admitted() is None



def test_postgresql_forecast_utc_day_can_use_adjacent_taipei_order_windows(intake_blank_db) -> None:
    day = FORECAST_TARGET_DAY
    eof = _at(day + timedelta(days=1), 18)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, runs = _seed_forecast_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        baseline = _forecast_rows(connection, tenant_id, store_id)[day]
        assert baseline["is_training_eligible"] is True

        _replace_utc_order_day_with_taipei_left(connection, day, runs[day])
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")
        right = _insert_taipei_right(connection, day, eof)
        with connection.transaction(force_rollback=True):
            _set_run(connection, right, "window_start = window_start + interval '1 microsecond'")
            assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")
        with connection.transaction(force_rollback=True):
            _set_run(connection, right, "source_database = 'another_source'")
            assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == eof
        assert recovered["daily_net_revenue"] == baseline["daily_net_revenue"]
        assert recovered["source_snapshot_ids"] == baseline["source_snapshot_ids"]


def test_postgresql_geographic_utc_labels_use_adjacent_taipei_order_windows(intake_blank_db) -> None:
    day = ORIGIN + timedelta(days=2)
    eof = _at(ORIGIN + timedelta(days=91), 2)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _, _, runs = _seed_point_in_time_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def geo_rows():
            return (
                connection.execute(
                    "SELECT is_training_eligible, feature_cutoff_time, label_maturity_time, label_run_ids "
                    "FROM model_ready.candidate_site_view WHERE tenant_id = %s AND store_id = %s",
                    (tenant_id, store_id),
                ).fetchone(),
                connection.execute(
                    "SELECT is_training_eligible, feature_cutoff_time, label_maturity_time, label_run_ids "
                    "FROM model_ready.heatzone_training_view "
                    "WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s",
                    (tenant_id, H3_INDEX, ORIGIN),
                ).fetchone(),
            )

        for eligible, cutoff, _, _ in geo_rows():
            assert eligible is True
            assert cutoff == _at(ORIGIN, 0)
        with connection.transaction(force_rollback=True):
            # A date-only legacy witness cannot cover over an observed but
            # premature modern EOF. A real closed UTC read settles both.
            modern = _insert_run(
                connection, name="geo-modern-utc-eof", source_kind="orders",
                partition_key=day.isoformat(), finished_at=_at(day, 23),
            )
            assert all(row[0] is False for row in geo_rows())
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET started_at = %s, finished_at = %s WHERE run_id = %s",
                (_at(day + timedelta(days=1), 1), eof, modern),
            )
            # The late EOF settles the day but does not move label maturity:
            # the label matures on source time, when the horizon's last UTC
            # order day closes, not when a platform run finished.
            for (eligible, cutoff, maturity, labels), horizon in zip(geo_rows(), (90, 28), strict=True):
                assert eligible is True
                assert cutoff == _at(ORIGIN, 0)
                assert maturity == cutoff + timedelta(days=horizon)
                assert str(modern) in labels
                assert str(runs[day]) not in labels

        _replace_utc_order_day_with_taipei_left(connection, day, runs[day])
        assert all(row[0] is False for row in geo_rows())
        with connection.transaction(force_rollback=True):
            # A date-shaped scheduling key does not make the shifted bounds UTC.
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET partition_key = %s WHERE run_id = %s",
                (day.isoformat(), runs[day]),
            )
            assert all(row[0] is False for row in geo_rows())
        right = _insert_taipei_right(connection, day, eof)
        # The Taipei windows touch the previous and next UTC days as well.
        # Those neighbors need affirmative UTC coverage beyond their old labels.
        for neighbor in (day - timedelta(days=1), day + timedelta(days=1)):
            _insert_run(
                connection, name=f"geo-settle-legacy-neighbor:{neighbor}", source_kind="orders",
                partition_key=neighbor.isoformat(), finished_at=_at(neighbor + timedelta(days=1), 1),
            )
        with connection.transaction(force_rollback=True):
            _set_run(connection, right, "window_start = window_start + interval '1 microsecond'")
            assert all(row[0] is False for row in geo_rows())
        with connection.transaction(force_rollback=True):
            key = f"{day}__{day}"
            _insert_run(
                connection, name="taipei-pair-unsettled-overlap", source_kind="orders", partition_key=key,
                window=BackfillWindow(_at(day, 10), _at(day, 12), key),
                finished_at=eof + timedelta(hours=1), partition_complete=False,
            )
            assert all(row[0] is False for row in geo_rows())
        for (eligible, cutoff, maturity, labels), horizon in zip(geo_rows(), (90, 28), strict=True):
            assert eligible is True
            assert cutoff == _at(ORIGIN, 0)
            assert maturity == cutoff + timedelta(days=horizon)
            assert {str(runs[day]), str(right)} <= set(labels)

        # The last prior day in [ORIGIN - 91, ORIGIN - 1) is ORIGIN - 2. Its
        # adjacent Taipei pair settles it; the day is available at the source
        # when it closes (ORIGIN - 1 00:00Z), so a right-hand EOF that only
        # finishes at or long after the cutoff (a backfill) still admits it.
        # Without the settling right-hand window the day fails closed.
        with connection.transaction(force_rollback=True):
            prior_last = ORIGIN - timedelta(days=2)
            _replace_utc_order_day_with_taipei_left(connection, prior_last, runs[prior_last])
            assert all(row[0] is False for row in geo_rows())
            prior_right = _insert_taipei_right(
                connection, prior_last, _at(ORIGIN - timedelta(days=1), 18),
            )
            _insert_run(
                connection,
                name="geo-settle-legacy-prior-neighbor",
                source_kind="orders",
                partition_key=(prior_last - timedelta(days=1)).isoformat(),
                started_at=_at(prior_last, 0),
                finished_at=_at(prior_last, 1),
            )
            for eligible, cutoff, _, _ in geo_rows():
                assert eligible is True
                assert cutoff == _at(ORIGIN, 0)

            for late_finish in (_at(ORIGIN, 0), _at(ORIGIN + timedelta(days=400), 0)):
                connection.execute(
                    "UPDATE data_plane.ingestion_runs SET finished_at = %s WHERE run_id = %s",
                    (late_finish, prior_right),
                )
                for eligible, cutoff, _, _ in geo_rows():
                    assert eligible is True
                    assert cutoff == _at(ORIGIN, 0)

            connection.execute(
                "UPDATE data_plane.ingestion_runs SET status = 'FAILED' WHERE run_id = %s",
                (prior_right,),
            )
            for eligible, cutoff, _, _ in geo_rows():
                assert eligible is False
                assert cutoff == _at(ORIGIN, 0)

        # The buffer day ORIGIN - 1 sits outside [ORIGIN - 91, ORIGIN - 1).
        # Replacing it with a Taipei pair whose right window touches ORIGIN
        # withdraws ORIGIN's legacy witness until ORIGIN and ORIGIN - 2 have
        # bounded UTC proofs, after which ORIGIN - 1's post-cutoff EOF does not
        # block eligibility.
        buffer_day = ORIGIN - timedelta(days=1)
        _replace_utc_order_day_with_taipei_left(connection, buffer_day, runs[buffer_day])
        _insert_taipei_right(connection, buffer_day, _at(ORIGIN, 18))
        site, heat = geo_rows()
        assert site[0] is False
        assert heat is None

        _insert_run(
            connection, name="geo-settle-legacy-origin", source_kind="orders",
            partition_key=ORIGIN.isoformat(), started_at=_at(ORIGIN + timedelta(days=1), 0),
            finished_at=_at(ORIGIN + timedelta(days=1), 1),
        )
        # ORIGIN - 2 lost its legacy witness when buffer_day's Taipei left
        # window overlapped it, so prior coverage stays incomplete until settled.
        for eligible, cutoff, _, _ in geo_rows():
            assert eligible is False
            assert cutoff == _at(ORIGIN, 0)

        _insert_run(
            connection, name="geo-settle-legacy-prior-last", source_kind="orders",
            partition_key=(ORIGIN - timedelta(days=2)).isoformat(),
            started_at=_at(ORIGIN - timedelta(days=1), 0),
            finished_at=_at(ORIGIN - timedelta(days=1), 1),
        )
        for eligible, cutoff, _, _ in geo_rows():
            assert eligible is True
            assert cutoff == _at(ORIGIN, 0)


def test_postgresql_geo_views_admit_modern_bounded_runs_with_strict_causal_prior_window(
    intake_blank_db,
) -> None:
    """Modern closed_order_segments bounded runs must not deadlock on prior 90d."""
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)

        # Seed 100% modern physically bounded UTC-day runs (no legacy_window).
        # Every run starts at window_end = (day + 1) 00:00Z and finishes 5m
        # later, satisfying closed_order_segments.started_at >= window_end.
        daily_runs: dict[date, UUID] = {}
        first_day = ORIGIN - timedelta(days=92)
        for offset in range(182):
            day = first_day + timedelta(days=offset)
            closed_at = _at(day + timedelta(days=1), 0)
            daily_runs[day] = _insert_run(
                connection,
                name=f"geo-bounded:{day.isoformat()}",
                source_kind="orders",
                partition_key=day.isoformat(),
                started_at=closed_at,
                finished_at=closed_at + timedelta(minutes=5),
                final_cursor=f"geo-bounded-cursor:{day.isoformat()}",
            )

        tenant_id, prior_store_id, _ = _insert_store(
            connection,
            tenant="bounded",
            store="prior",
            opened_on=date(2024, 1, 1),
        )
        _, target_store_id, _ = _insert_store(
            connection,
            tenant="bounded",
            store="target",
            opened_on=ORIGIN,
        )

        # Exact boundary transactions on prior_store in the same H3 cell:
        # - ORIGIN - 92 (before [cutoff-91, cutoff-1)) -> excluded
        # - ORIGIN - 91 (inclusive start of 90d window) -> in 90d only
        # - ORIGIN - 30 (before 28d window [cutoff-29, cutoff-1)) -> in 90d only
        # - ORIGIN - 29 (inclusive start of 28d window) -> in 90d and 28d
        # - ORIGIN - 2  (final day of prior window, settled on ORIGIN - 1) -> in 90d and 28d
        # - ORIGIN - 1  (1-day settlement buffer, run finishes on ORIGIN 00:05Z) -> excluded
        boundary_txns = (
            ("bounded-before-d-92", _at(ORIGIN - timedelta(days=92), 23), 11.0),
            ("bounded-start-d-91", _at(ORIGIN - timedelta(days=91), 0), 100.0),
            ("bounded-before-28d-d-30", _at(ORIGIN - timedelta(days=30), 12), 200.0),
            ("bounded-start-28d-d-29", _at(ORIGIN - timedelta(days=29), 0), 300.0),
            ("bounded-end-d-2", _at(ORIGIN - timedelta(days=2), 20), 400.0),
            ("bounded-buffer-d-1", _at(ORIGIN - timedelta(days=1), 0), 500.0),
        )
        for name, event_time, amount in boundary_txns:
            _insert_transaction(
                connection,
                tenant_id=tenant_id,
                store_id=prior_store_id,
                name=name,
                event_time=event_time,
                amount=amount,
                daily_runs=daily_runs,
            )
            _set_run(
                connection,
                daily_runs[event_time.date()],
                "processed_count = processed_count + 1, valid_loaded = valid_loaded + 1",
            )

        # Realistic post-close ingestion/projection timestamps on ORIGIN - 1 for
        # the ORIGIN - 2 transaction: after window_end, still strictly < ORIGIN 00:00Z.
        last_prior_txn_id = _id("transaction:bounded-end-d-2")
        last_prior_closed = _at(ORIGIN - timedelta(days=1), 0)
        connection.execute(
            "UPDATE core.transactions SET ingested_at = %s WHERE transaction_id = %s",
            (last_prior_closed + timedelta(minutes=2), last_prior_txn_id),
        )
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
            (last_prior_closed + timedelta(minutes=3), last_prior_txn_id),
        )

        # Label transaction on target_store within [ORIGIN, ORIGIN + 28d).
        label_day = ORIGIN + timedelta(days=10)
        _insert_transaction(
            connection,
            tenant_id=tenant_id,
            store_id=target_store_id,
            name="bounded-label",
            event_time=_at(label_day, 10),
            amount=900.0,
            daily_runs=daily_runs,
        )
        _set_run(
            connection,
            daily_runs[label_day],
            "processed_count = processed_count + 1, valid_loaded = valid_loaded + 1",
        )

        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def fetch_site() -> dict[str, Any]:
            rows = _rows_as_dicts(
                connection,
                """
                SELECT *
                FROM model_ready.candidate_site_view
                WHERE tenant_id = %s AND store_id = %s
                """,
                (tenant_id, target_store_id),
            )
            assert len(rows) == 1
            return rows[0]

        def fetch_zone() -> dict[str, Any]:
            rows = _rows_as_dicts(
                connection,
                """
                SELECT *
                FROM model_ready.heatzone_training_view
                WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s
                """,
                (tenant_id, H3_INDEX, ORIGIN),
            )
            assert len(rows) == 1
            return rows[0]

        # Source-time availability: the last prior day closes at ORIGIN - 1
        # 00:00Z and its transaction was observed one hour after the event,
        # independent of when the runs finished or lineage was projected.
        expected_partition_ready_at = last_prior_closed
        expected_transaction_ready_at = _at(ORIGIN - timedelta(days=2), 21)
        d_91_run = str(daily_runs[ORIGIN - timedelta(days=91)])
        d_2_run = str(daily_runs[ORIGIN - timedelta(days=2)])
        d_1_run = str(daily_runs[ORIGIN - timedelta(days=1)])

        site = fetch_site()
        assert site["is_training_eligible"] is True
        assert site["exclusion_reason"] is None
        assert site["data_quality_score"] == pytest.approx(1.0)
        assert site["prior_90d_cell_net_revenue"] == pytest.approx(1000.0)
        assert site["prior_90d_cell_transaction_count"] == 4
        assert site["prior_90d_cell_store_count"] == 1
        assert site["realized_90d_net_revenue"] == pytest.approx(900.0)
        assert site["feature_cutoff_time"] == _at(ORIGIN, 0)
        assert site["feature_partition_available_at"] == expected_partition_ready_at
        assert site["feature_transaction_available_at"] == expected_transaction_ready_at
        assert site["feature_snapshot_time"] == expected_partition_ready_at
        assert (
            site["feature_snapshot_time"]
            < site["prediction_origin_time"]
            < site["label_maturity_time"]
        )
        assert len(site["feature_run_ids"]) == 90
        assert d_91_run in site["feature_run_ids"]
        assert d_2_run in site["feature_run_ids"]
        assert d_1_run not in site["feature_run_ids"]
        assert str(_id("snapshot:bounded-start-d-91")) in site["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-end-d-2")) in site["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-before-d-92")) not in site["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-buffer-d-1")) not in site["source_snapshot_ids"]

        zone = fetch_zone()
        assert zone["is_training_eligible"] is True
        assert zone["exclusion_reason"] is None
        assert zone["data_quality_score"] == pytest.approx(1.0)
        assert zone["prior_90d_cell_net_revenue"] == pytest.approx(1000.0)
        assert zone["prior_90d_transaction_count"] == 4
        assert zone["prior_90d_transaction_days"] == 4
        assert zone["prior_28d_cell_net_revenue"] == pytest.approx(700.0)
        assert zone["prior_28d_transaction_count"] == 2
        assert zone["realized_28d_cell_net_revenue"] == pytest.approx(900.0)
        assert zone["feature_cutoff_time"] == _at(ORIGIN, 0)
        assert zone["feature_partition_available_at"] == expected_partition_ready_at
        assert zone["feature_transaction_available_at"] == expected_transaction_ready_at
        assert zone["feature_snapshot_time"] == expected_partition_ready_at
        assert (
            zone["feature_snapshot_time"]
            < zone["prediction_origin_time"]
            < zone["label_maturity_time"]
        )
        assert len(zone["feature_run_ids"]) == 90
        assert d_91_run in zone["feature_run_ids"]
        assert d_2_run in zone["feature_run_ids"]
        assert d_1_run not in zone["feature_run_ids"]
        assert str(_id("snapshot:bounded-start-d-91")) in zone["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-end-d-2")) in zone["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-before-d-92")) not in zone["source_snapshot_ids"]
        assert str(_id("snapshot:bounded-buffer-d-1")) not in zone["source_snapshot_ids"]

        # 1. Late settlement of ORIGIN - 2 (at the cutoff, or a backfill long
        # after it) keeps the day on its source close time and stays eligible.
        for late_finish in (_at(ORIGIN, 0), _at(ORIGIN + timedelta(days=400), 0)):
            with connection.transaction(force_rollback=True):
                connection.execute(
                    "UPDATE data_plane.ingestion_runs SET finished_at = %s WHERE run_id = %s",
                    (late_finish, daily_runs[ORIGIN - timedelta(days=2)]),
                )
                for row in (fetch_site(), fetch_zone()):
                    assert row["is_training_eligible"] is True
                    assert row["exclusion_reason"] is None
                    assert row["feature_partition_available_at"] == expected_partition_ready_at

        # 2. Premature open-window run (started_at < window_end) violates
        # closed_order_segments and fails closed.
        with connection.transaction(force_rollback=True):
            _set_run(
                connection,
                daily_runs[ORIGIN - timedelta(days=2)],
                "started_at = window_end - interval '1 second'",
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"

        # 3. Incomplete ORIGIN - 91 partition drops prior_covered_days to 89.
        with connection.transaction(force_rollback=True):
            _set_run(
                connection,
                daily_runs[ORIGIN - timedelta(days=91)],
                "partition_complete = FALSE",
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"

        # 4. Incomplete ORIGIN - 1 buffer day does not break [ORIGIN-91, ORIGIN-1).
        with connection.transaction(force_rollback=True):
            _set_run(
                connection,
                daily_runs[ORIGIN - timedelta(days=1)],
                "partition_complete = FALSE",
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is True
                assert row["exclusion_reason"] is None

        # 5. Bounded resumed chunk chain on ORIGIN - 2 settles the day; its
        # availability is the day close, whenever the EOF finished. Without the
        # resumed EOF the partial chunk leaves the day unsettled.
        with connection.transaction(force_rollback=True):
            prior_last = ORIGIN - timedelta(days=2)
            _set_run(connection, daily_runs[prior_last], "partition_complete = FALSE")
            resumed_eof_at = last_prior_closed + timedelta(minutes=10)
            resumed_eof = _insert_run(
                connection,
                name="geo-bounded-d-2-resume-eof",
                source_kind="orders",
                partition_key=prior_last.isoformat(),
                resumed_from=f"geo-bounded-cursor:{prior_last.isoformat()}",
                final_cursor=f"geo-bounded-cursor:{prior_last.isoformat()}",
                started_at=last_prior_closed + timedelta(minutes=6),
                finished_at=resumed_eof_at,
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is True
                assert row["feature_partition_available_at"] == expected_partition_ready_at
                assert str(resumed_eof) in row["feature_run_ids"]

            connection.execute(
                "UPDATE data_plane.ingestion_runs SET finished_at = %s WHERE run_id = %s",
                (_at(ORIGIN, 0), resumed_eof),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is True
                assert row["feature_partition_available_at"] == expected_partition_ready_at

            connection.execute(
                "UPDATE data_plane.ingestion_runs SET status = 'FAILED' WHERE run_id = %s",
                (resumed_eof,),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"

        # 6. Transaction lineage projected at (or long after) the cutoff is a
        # platform clock and does not block; a projection that precedes the
        # source observation still fails the lineage sanity check.
        for late_projection in (_at(ORIGIN, 0), _at(ORIGIN + timedelta(days=400), 0)):
            with connection.transaction(force_rollback=True):
                connection.execute(
                    "UPDATE core.transactions SET ingested_at = %s WHERE transaction_id = %s",
                    (late_projection, last_prior_txn_id),
                )
                connection.execute(
                    "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
                    (late_projection, last_prior_txn_id),
                )
                for row in (fetch_site(), fetch_zone()):
                    assert row["is_training_eligible"] is True
                    assert row["exclusion_reason"] is None
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
                (_at(ORIGIN - timedelta(days=2), 20), last_prior_txn_id),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"

        # 7. A prior transaction observed after the cutoff stays excluded from
        # prior features in both views (no leakage). Observed exactly at the
        # cutoff, SiteScore admits it as-of the opening instant while HeatZone
        # keeps its strict before-origin comparison.
        for observed, site_eligible, zone_eligible in (
            (_at(ORIGIN, 1), False, False),
            (_at(ORIGIN, 0), True, False),
        ):
            with connection.transaction(force_rollback=True):
                connection.execute(
                    "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                    "WHERE transaction_id = %s",
                    (observed, _at(ORIGIN + timedelta(days=400), 0), last_prior_txn_id),
                )
                connection.execute(
                    "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
                    (_at(ORIGIN + timedelta(days=400), 0), last_prior_txn_id),
                )
                for row, eligible in ((fetch_site(), site_eligible), (fetch_zone(), zone_eligible)):
                    assert row["feature_transaction_available_at"] == observed
                    assert row["is_training_eligible"] is eligible
                    assert row["exclusion_reason"] == (
                        None if eligible else "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"
                    )

        # 8. An order projected by a run left RUNNING counts only once the shared
        # settlement relation admits that run: a later full reread containing
        # the order, plus a recorded approval that is still active.
        with connection.transaction(force_rollback=True):
            prior_last = ORIGIN - timedelta(days=2)
            stranded = _insert_run(
                connection, name="geo-bounded-stranded", source_kind="orders",
                partition_key=prior_last.isoformat(), status="RUNNING", reconciled=False,
                partition_complete=False, started_at=last_prior_closed + timedelta(minutes=10),
                finished_at=None,
            )
            owned = connection.execute(
                "UPDATE data_plane.canonical_lineage SET run_id = %s WHERE canonical_id = %s "
                "AND canonical_table = 'core.transactions' RETURNING source_snapshot_id",
                (stranded, last_prior_txn_id),
            ).fetchone()[0]
            reread_at = _at(ORIGIN + timedelta(days=400), 0)
            reread = _insert_run(
                connection, name="geo-bounded-stranded-reread", source_kind="orders",
                partition_key=prior_last.isoformat(), processed_count=1, valid_loaded=1,
                started_at=reread_at, finished_at=reread_at + timedelta(minutes=5),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
            connection.execute(
                "INSERT INTO model_ready.order_run_settlement_approvals (run_id, completion_run_id, "
                "run_status, run_processed_count, completion_finished_at, reread_snapshot_ids, reason, "
                "evidence_ref, approved_by, approved_at, recorded_by) VALUES (%s, %s, 'RUNNING', 0, %s, "
                "%s, 'SIMULATED', 'SIMULATED', 'approver', now() - interval '1 minute', 'operator')",
                (stranded, reread, reread_at + timedelta(minutes=5), [owned]),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is True
                assert row["exclusion_reason"] is None
            connection.execute(
                "UPDATE model_ready.order_run_settlement_approvals "
                "SET revoked_at = now(), revoked_by = 'operator', revoke_reason = 'SIMULATED'"
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False


def test_postgresql_geo_views_admit_backfilled_history_on_source_time(intake_blank_db) -> None:
    """History backfilled long after it happened trains on source time.

    One backfill pass loads every order day through the CLI's bounded daily
    windows, plus the store identities, geography and lineage, all finishing
    far after the openings/origins. Point-in-time admission reads only source
    time: order event/observation time, place valid_from and UTC day close.
    """
    backfilled_at = _at(ORIGIN + timedelta(days=400), 3)
    windows = _windows(
        _at(ORIGIN - timedelta(days=92), 0),
        _at(ORIGIN + timedelta(days=90), 0),
        partition_days=1,
        max_partitions=200,
    )
    assert len(windows) == 182
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        daily_runs: dict[date, UUID] = {}
        for window in windows:
            day = window.start.date()
            daily_runs[day] = _insert_run(
                connection,
                name=f"geo-backfill:{day.isoformat()}",
                source_kind="orders",
                partition_key=window.partition_key,
                window=window,
                started_at=backfilled_at,
                finished_at=backfilled_at + timedelta(hours=1),
                final_cursor=f"geo-backfill-cursor:{day.isoformat()}",
            )

        tenant_id, prior_store_id, _ = _insert_store(
            connection, tenant="backfill", store="prior", opened_on=date(2024, 6, 1),
        )
        _, target_store_id, _ = _insert_store(
            connection, tenant="backfill", store="target", opened_on=ORIGIN,
        )
        for name, store_id, event_time, amount in (
            ("backfill-prior", prior_store_id, _at(ORIGIN - timedelta(days=2), 20), 400.0),
            ("backfill-label", target_store_id, _at(ORIGIN + timedelta(days=10), 10), 900.0),
        ):
            _insert_transaction(
                connection, tenant_id=tenant_id, store_id=store_id, name=name,
                event_time=event_time, amount=amount, daily_runs=daily_runs,
            )
            _set_run(
                connection,
                daily_runs[event_time.date()],
                "processed_count = processed_count + 1, valid_loaded = valid_loaded + 1",
            )
        # Every platform clock lands at the backfill, far after the history.
        # The source place of the target store is created at its opening
        # instant; the prior store's place predates the HeatZone origin.
        connection.execute(
            "UPDATE core.transactions SET ingested_at = %s", (backfilled_at + timedelta(hours=2),),
        )
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET projected_at = %s",
            (backfilled_at + timedelta(hours=2),),
        )
        connection.execute(
            "UPDATE data_plane.ingestion_runs SET started_at = %s, finished_at = %s "
            "WHERE source_kind = 'place'",
            (backfilled_at, backfilled_at + timedelta(hours=1)),
        )
        connection.execute(
            "UPDATE data_plane.place_geography SET observed_at = %s", (backfilled_at,),
        )
        connection.execute(
            "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
            (_at(ORIGIN, 0), target_store_id),
        )
        prior_place_created = _at(date(2024, 5, 20), 9)
        connection.execute(
            "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
            (prior_place_created, prior_store_id),
        )
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def fetch_site() -> dict[str, Any]:
            rows = _rows_as_dicts(
                connection,
                "SELECT * FROM model_ready.candidate_site_view WHERE tenant_id = %s AND store_id = %s",
                (tenant_id, target_store_id),
            )
            assert len(rows) == 1
            return rows[0]

        def fetch_zone() -> dict[str, Any] | None:
            rows = _rows_as_dicts(
                connection,
                "SELECT * FROM model_ready.heatzone_training_view "
                "WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s",
                (tenant_id, H3_INDEX, ORIGIN),
            )
            assert len(rows) <= 1
            return rows[0] if rows else None

        cutoff = _at(ORIGIN, 0)
        day_close = _at(ORIGIN - timedelta(days=1), 0)
        observed = _at(ORIGIN - timedelta(days=2), 21)

        # (a) The backfilled history yields eligible rows with realized labels.
        site = fetch_site()
        assert site["is_training_eligible"] is True
        assert site["exclusion_reason"] is None
        assert site["data_quality_score"] == pytest.approx(1.0)
        assert site["prior_90d_cell_net_revenue"] == pytest.approx(400.0)
        assert site["realized_90d_net_revenue"] == pytest.approx(900.0)
        assert site["feature_cutoff_time"] == cutoff
        assert site["feature_identity_available_at"] == cutoff
        assert site["feature_transaction_available_at"] == observed
        assert site["feature_partition_available_at"] == day_close
        assert site["feature_snapshot_time"] == cutoff
        assert site["label_maturity_time"] == cutoff + timedelta(days=90)
        assert len(site["feature_run_ids"]) == 90
        assert len(site["label_run_ids"]) == 90

        zone = fetch_zone()
        assert zone is not None
        assert zone["is_training_eligible"] is True
        assert zone["exclusion_reason"] is None
        assert zone["data_quality_score"] == pytest.approx(1.0)
        assert zone["prior_90d_cell_net_revenue"] == pytest.approx(400.0)
        assert zone["realized_28d_cell_net_revenue"] == pytest.approx(900.0)
        assert zone["prior_opened_store_count"] == 1
        assert zone["feature_identity_available_at"] == prior_place_created
        assert zone["feature_transaction_available_at"] == observed
        assert zone["feature_partition_available_at"] == day_close
        assert zone["feature_snapshot_time"] == day_close
        assert zone["label_maturity_time"] == cutoff + timedelta(days=28)

        prior_txn_id = _id("transaction:backfill-prior")

        # (b) A prior transaction observed after the cutoff stays excluded.
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE core.transactions SET observation_time = %s WHERE transaction_id = %s",
                (cutoff + timedelta(seconds=1), prior_txn_id),
            )
            for row in (fetch_site(), fetch_zone()):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"

        # (c) A store whose source place is created after the cutoff has no
        # point-in-time identity. For HeatZone, a place created exactly at the
        # origin fails its strict before-origin identity check.
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
                (cutoff + timedelta(seconds=1), target_store_id),
            )
            site = fetch_site()
            assert site["is_training_eligible"] is False
            assert site["exclusion_reason"] == "GEO_IDENTITY_MISSING"
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
                (cutoff, prior_store_id),
            )
            zone = fetch_zone()
            assert zone is not None
            assert zone["is_training_eligible"] is False
            assert zone["exclusion_reason"] == "IDENTITY_LINEAGE_NOT_POINT_IN_TIME"
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
                (cutoff + timedelta(seconds=1), prior_store_id),
            )
            # Its orders have no as-of geography, so the cell has no prior
            # evidence at all (an empty prior set is never lineage-complete).
            assert fetch_zone() is None
            site = fetch_site()
            assert site["is_training_eligible"] is False
            assert site["prior_90d_cell_transaction_count"] == 0
            assert site["exclusion_reason"] == "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"

        # (d) Missing or unreconciled order days still break coverage, and a
        # backfill run that has not finished proves nothing.
        prior_day = ORIGIN - timedelta(days=50)
        label_day = ORIGIN + timedelta(days=5)
        for update, day, site_reason, zone_reason in (
            (
                "reconciled = FALSE",
                prior_day,
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
            ),
            (
                "finished_at = NULL",
                prior_day,
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
            ),
            (
                "reconciled = FALSE",
                label_day,
                "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE",
                "LABEL_28D_PARTITION_COVERAGE_INCOMPLETE",
            ),
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, daily_runs[day], update)
                for row, reason in ((fetch_site(), site_reason), (fetch_zone(), zone_reason)):
                    assert row["is_training_eligible"] is False
                    assert row["exclusion_reason"] == reason
        with connection.transaction(force_rollback=True):
            connection.execute(
                "DELETE FROM data_plane.ingestion_runs WHERE run_id = %s", (daily_runs[label_day],),
            )
            for row, reason in (
                (fetch_site(), "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE"),
                (fetch_zone(), "LABEL_28D_PARTITION_COVERAGE_INCOMPLETE"),
            ):
                assert row["is_training_eligible"] is False
                assert row["exclusion_reason"] == reason


@pytest.mark.parametrize("old_proof", ("open-eof", "missing-root", "open-root"))
def test_postgresql_forecast_eof_requires_a_closed_root(intake_blank_db, old_proof) -> None:
    day = FORECAST_TARGET_DAY
    window_end = _at(day + timedelta(days=1), 0)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, runs = _seed_forecast_history(connection)
        fixture_run = runs[day]
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        assert _forecast_target(connection, tenant_id, store_id) == (True, None)

        if old_proof in ("open-eof", "open-root"):
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET started_at = %s, partition_complete = %s WHERE run_id = %s",
                (window_end - timedelta(seconds=1), old_proof == "open-eof", fixture_run),
            )
        if old_proof == "missing-root":
            _set_run(connection, fixture_run, "resumed_from = 'unproven-order-cursor'")
        if old_proof == "open-root":
            _insert_run(
                connection, name="historical-resume-after-open", source_kind="orders",
                partition_key=day.isoformat(), resumed_from=f"forecast-cursor:{day}",
                finished_at=window_end + timedelta(hours=1),
            )
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        # A real closed-window reread can settle the former runs without
        # changing original lineage or declaring their old EOF authoritative.
        recovered_at = window_end + timedelta(hours=2)
        _insert_run(
            connection, name="closed-forecast-reread", source_kind="orders",
            partition_key=day.isoformat(), finished_at=recovered_at,
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == recovered_at
        assert connection.execute(
            "SELECT count(*) FROM data_plane.canonical_lineage WHERE run_id = %s", (fixture_run,),
        ).fetchone() == (1,)


def test_postgresql_forecast_overlapping_premature_eof_waits_for_recovery(intake_blank_db) -> None:
    day = FORECAST_TARGET_DAY
    full_day_end = _at(day + timedelta(days=1), 0)
    window = BackfillWindow(_at(day, 3), _at(day, 8), f"{day}__{day}")
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _ = _seed_forecast_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        _insert_run(
            connection, name="historical-open-overlap", source_kind="orders",
            partition_key=window.partition_key, window=window,
            started_at=window.end - timedelta(minutes=1),
            finished_at=full_day_end + timedelta(hours=1),
        )
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        recovered_at = full_day_end + timedelta(hours=2)
        _insert_run(
            connection, name="recovered-overlap", source_kind="orders",
            partition_key=window.partition_key, window=window, finished_at=recovered_at,
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == recovered_at


def test_postgresql_forecast_overlap_requires_independently_settled_eof(intake_blank_db) -> None:
    day = FORECAST_TARGET_DAY
    legacy_day = day + timedelta(days=2)
    subwindow = BackfillWindow(_at(day, 3), _at(day, 8), legacy_day.isoformat())
    covering_end = _at(legacy_day + timedelta(days=1), 0)
    covering_window = BackfillWindow(subwindow.start, covering_end, f"{day}__{covering_end.date()}")
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _ = _seed_forecast_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        _insert_run(
            connection, name="historical-overlap-before-legacy", source_kind="orders",
            partition_key=subwindow.partition_key, window=subwindow,
            finished_at=_at(day + timedelta(days=1), 1),
        )
        # Same key with no physical bounds is unresolved in the subwindow's
        # proof. Its apparent date is outside the event day it could affect.
        _insert_run(
            connection, name="historical-overlap-legacy", source_kind="orders",
            partition_key=subwindow.partition_key, legacy_window=True,
            finished_at=covering_end + timedelta(hours=1),
        )
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        recovered_at = covering_end + timedelta(hours=2)
        _insert_run(
            connection, name="closed-covering-reread", source_kind="orders",
            partition_key=covering_window.partition_key, window=covering_window,
            finished_at=recovered_at,
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == recovered_at


@pytest.mark.parametrize("legacy_status", ("SUCCEEDED", "FAILED"))
def test_postgresql_forecast_legacy_coverage_includes_start_midnight(intake_blank_db, legacy_status) -> None:
    day = FORECAST_TARGET_DAY
    window_end = _at(day + timedelta(days=1), 0)
    afternoon = BackfillWindow(_at(day, 12), window_end, f"{day}__{window_end.date()}")
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _ = _seed_forecast_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        _insert_run(
            connection, name="legacy-unknown-start", source_kind="orders", partition_key=f"{day}__{day}",
            legacy_window=True, partition_complete=False, status=legacy_status,
            reconciled=legacy_status == "SUCCEEDED", finished_at=window_end + timedelta(hours=1),
        )
        _insert_run(
            connection, name="afternoon-cannot-cover-legacy", source_kind="orders",
            partition_key=afternoon.partition_key, window=afternoon,
            finished_at=window_end + timedelta(hours=2),
        )
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        covered_at = window_end + timedelta(hours=3)
        _insert_run(
            connection, name="midnight-covering-reread", source_kind="orders", partition_key=day.isoformat(),
            finished_at=covered_at,
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == covered_at


def test_postgresql_forecast_only_settles_segments_on_a_rooted_eof_path(intake_blank_db) -> None:
    day = FORECAST_TARGET_DAY
    window_end = _at(day + timedelta(days=1), 0)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, _ = _seed_forecast_history(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()
        _insert_run(
            connection, name="forecast-rooted-prefix", source_kind="orders",
            partition_key=day.isoformat(), final_cursor="shared-end", partition_complete=False,
            finished_at=window_end + timedelta(hours=1),
        )
        _insert_run(
            connection, name="forecast-rootless-side-branch", source_kind="orders",
            partition_key=day.isoformat(), resumed_from="unproven-prefix", final_cursor="shared-end",
            partition_complete=False, finished_at=window_end + timedelta(hours=2),
        )
        _insert_run(
            connection, name="forecast-rooted-eof-with-side-branch", source_kind="orders",
            partition_key=day.isoformat(), resumed_from="shared-end",
            finished_at=window_end + timedelta(hours=3),
        )
        assert _forecast_target(connection, tenant_id, store_id) == (False, "SOURCE_RUN_NOT_COMPLETE")

        recovered_at = window_end + timedelta(hours=4)
        _insert_run(
            connection, name="forecast-fresh-after-side-branch", source_kind="orders",
            partition_key=day.isoformat(), finished_at=recovered_at,
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)[day]
        assert recovered["is_training_eligible"] is True
        assert recovered["label_maturity_time"] == recovered_at


def test_postgresql_forecast_view_admits_only_eof_proven_target_and_prior_partitions(
    intake_blank_db,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0),
        _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
        10,
    )
    expected_query_sha256 = hashlib.sha256(
        (
            f"{spec.relation}|{','.join(spec.required_columns)}|"
            f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}"
        ).encode()
    ).hexdigest()

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        digest = hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest()
        assert installed["sql_sha256"] == digest
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == digest
        source = PostgresModelReadySource(client)
        target_run = daily_runs[FORECAST_TARGET_DAY]
        prior_run = daily_runs[FORECAST_PRIOR_DAY]

        def assert_target_refused(reason: str) -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        # Complete positive through the original installed contract and loader.
        baseline = _forecast_rows(connection, tenant_id, store_id)
        target = baseline[FORECAST_TARGET_DAY]
        assert target["is_training_eligible"] is True
        assert target["exclusion_reason"] is None
        assert target["daily_net_revenue"] == pytest.approx(128.0)
        assert target["label_maturity_time"] == _at(
            FORECAST_TARGET_DAY + timedelta(days=1), 0
        ) + timedelta(minutes=2)
        assert len(target["source_snapshot_ids"]) == 29
        assert [day for day, row in baseline.items() if row["is_training_eligible"]] == [
            FORECAST_TARGET_DAY
        ]
        loaded = source.load(spec, bounds)
        assert loaded.relation == "model_ready.forecast_training_view"
        assert loaded.bounds == bounds
        assert loaded.query_sha256 == expected_query_sha256
        assert len(loaded.rows) == 1
        (loaded_row,) = loaded.rows
        assert loaded_row["view_version"] == spec.expected_view_version
        assert loaded_row["tenant_id"] == tenant_id
        assert loaded_row["store_id"] == store_id
        assert loaded_row["date"] == FORECAST_TARGET_DAY
        assert loaded_row["label_maturity_time"] == target["label_maturity_time"]

        # A reconciled, succeeded target chunk that stopped at its record bound
        # is not a complete day: its revenue must not become an admitted label.
        target_negatives = (
            ("partition_complete = FALSE", "SOURCE_RUN_NOT_COMPLETE"),
            ("status = 'RUNNING', finished_at = NULL", "SOURCE_RUN_NOT_COMPLETE"),
            ("status = 'FAILED'", "SOURCE_RUN_NOT_COMPLETE"),
            ("status = 'RECONCILIATION_FAILED', reconciled = FALSE", "SOURCE_RUN_NOT_COMPLETE"),
            ("reconciled = FALSE", "SOURCE_RUN_NOT_COMPLETE"),
            ("quarantined_count = 1, processed_count = 2", "SOURCE_RUN_NOT_COMPLETE"),
        )
        for assignment, reason in target_negatives:
            with connection.transaction(force_rollback=True):
                _set_run(connection, target_run, assignment)
                assert_target_refused(reason)

        # Missing lineage for one of the target day's transactions cannot be
        # hidden by the lineage of another transaction on the same day.
        with connection.transaction(force_rollback=True):
            connection.execute(
                """
                INSERT INTO core.transactions (
                    transaction_id, store_id, event_time, observation_time,
                    ingested_at, net_amount, currency, transaction_status
                ) VALUES (%s, %s, %s, %s, %s, 7, 'TWD', 'succeeded')
                """,
                (
                    _id("transaction:forecast:target-without-lineage"),
                    store_id,
                    _at(FORECAST_TARGET_DAY, 11),
                    _at(FORECAST_TARGET_DAY, 12),
                    _at(FORECAST_TARGET_DAY, 13),
                ),
            )
            assert_target_refused("SOURCE_LINEAGE_INCOMPLETE")

        # Every one of the 28 prior feature days is protected as well; a
        # complete target alone cannot admit an incomplete prior input.
        prior_negatives = (
            "partition_complete = FALSE",
            "status = 'RUNNING', finished_at = NULL",
            "status = 'FAILED'",
            "reconciled = FALSE",
            "quarantined_count = 1, processed_count = 2",
        )
        for assignment in prior_negatives:
            with connection.transaction(force_rollback=True):
                _set_run(connection, prior_run, assignment)
                assert_target_refused("PRIOR_SOURCE_NOT_COMPLETE")
        with connection.transaction(force_rollback=True):
            connection.execute(
                "DELETE FROM data_plane.canonical_lineage WHERE canonical_id = %s",
                (_id(f"transaction:forecast:{FORECAST_PRIOR_DAY.isoformat()}"),),
            )
            assert_target_refused("PRIOR_SOURCE_NOT_COMPLETE")

        # Completion evidence must come from an orders partition whose window
        # covers the target date and that reached EOF after the target chunk.
        unrelated_completions = (
            ("trade", FORECAST_TARGET_DAY.isoformat(), _at(FORECAST_TARGET_DAY + timedelta(days=2), 6)),
            ("orders", (FORECAST_TARGET_DAY + timedelta(days=1)).isoformat(), _at(FORECAST_TARGET_DAY + timedelta(days=2), 6)),
            ("orders", f"{FORECAST_FIRST_DAY.isoformat()}__{FORECAST_TARGET_DAY.isoformat()}", _at(FORECAST_TARGET_DAY + timedelta(days=2), 6)),
            ("orders", FORECAST_TARGET_DAY.isoformat(), _at(FORECAST_TARGET_DAY, 22)),
        )
        for index, (source_kind, partition_key, finished_at) in enumerate(unrelated_completions):
            with connection.transaction(force_rollback=True):
                _set_run(connection, target_run, "partition_complete = FALSE")
                _insert_run(
                    connection,
                    name=f"forecast-unrelated-completion:{index}",
                    source_kind=source_kind,
                    partition_key=partition_key,
                    finished_at=finished_at,
                )
                assert_target_refused("SOURCE_RUN_NOT_COMPLETE")

        # Bounded resume: the earlier chunk stays partial, and a zero-new-row
        # resume of the same partition reaches EOF later. The day is admitted,
        # but only from the EOF proof onwards -- never retroactively.
        target_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=3), 6)
        with connection.transaction(force_rollback=True):
            _set_run(connection, target_run, "partition_complete = FALSE")
            _insert_run(
                connection,
                name="forecast-target-resume-eof",
                resumed_from=f"forecast-cursor:{FORECAST_TARGET_DAY.isoformat()}",
                source_kind="orders",
                partition_key=FORECAST_TARGET_DAY.isoformat(),
                finished_at=target_eof_at,
            )
            resumed = _forecast_rows(connection, tenant_id, store_id)[FORECAST_TARGET_DAY]
            assert resumed["is_training_eligible"] is True
            assert resumed["exclusion_reason"] is None
            assert resumed["daily_net_revenue"] == pytest.approx(128.0)
            assert resumed["label_maturity_time"] == target_eof_at
            assert resumed["feature_snapshot_time"] == target_eof_at
            assert resumed["prediction_origin_time"] == target_eof_at + timedelta(microseconds=1)
            (resumed_row,) = source.load(spec, bounds).rows
            assert resumed_row["label_maturity_time"] == target_eof_at

        # A resumed chain that quarantined a record before reaching EOF has
        # silently dropped a transaction and cannot prove the day complete.
        with connection.transaction(force_rollback=True):
            _set_run(connection, target_run, "partition_complete = FALSE")
            _insert_run(
                connection,
                name="forecast-target-quarantined-chunk",
                source_kind="orders",
                partition_key=FORECAST_TARGET_DAY.isoformat(),
                finished_at=_at(FORECAST_TARGET_DAY + timedelta(days=1), 6),
                processed_count=1,
                quarantined_count=1,
                partition_complete=False,
            )
            _insert_run(
                connection,
                name="forecast-target-resume-eof-after-quarantine",
                resumed_from="quarantined-chunk-last-order",
                source_kind="orders",
                partition_key=FORECAST_TARGET_DAY.isoformat(),
                finished_at=target_eof_at,
            )
            assert_target_refused("SOURCE_RUN_NOT_COMPLETE")

        # fail_run only sets status/error/finished_at, so a resumed chunk that
        # quarantined a record, advanced the checkpoint and then raised keeps
        # schema-default zero counters. Neither that FAILED chunk nor an
        # abandoned RUNNING one may be skipped by a later zero-row EOF proof,
        # for the target day or for any of its 28 prior feature days.
        uncounted_chunks = (
            ("failed", "FAILED", _at(FORECAST_TARGET_DAY + timedelta(days=1), 6)),
            ("abandoned", "RUNNING", None),
        )
        for day, run, reason in (
            (FORECAST_TARGET_DAY, target_run, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, prior_run, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            for label, status, finished_at in uncounted_chunks:
                with connection.transaction(force_rollback=True):
                    _set_run(connection, run, "partition_complete = FALSE")
                    _insert_run(
                        connection,
                        name=f"forecast-uncounted-chunk:{day.isoformat()}:{label}",
                        source_kind="orders",
                        partition_key=day.isoformat(),
                        finished_at=finished_at,
                        status=status,
                        reconciled=False,
                        partition_complete=False,
                    )
                    _insert_run(
                        connection,
                        name=f"forecast-uncounted-chunk-eof:{day.isoformat()}:{label}",
                        resumed_from="uncounted-chunk-last-order",
                        source_kind="orders",
                        partition_key=day.isoformat(),
                        finished_at=target_eof_at,
                    )
                    assert_target_refused(reason)

        # The original full-day run R0 stays SUCCEEDED/EOF. A later run reading
        # the same UTC day -- a rematerialization of the daily partition with a
        # new run id, or a backfill window reaching that day -- that quarantined
        # a later-inserted order (processed=quarantined=1, valid=0, still
        # reconciled), failed after quarantining it with schema-default zero
        # counters, failed reconciliation, or is still running adds no
        # canonical lineage and leaves R0 untouched. R0 must not keep admitting
        # the now-incomplete target label or prior feature day.
        later_at = _at(FORECAST_TARGET_DAY + timedelta(days=6), 6)
        later_bad_runs: tuple[tuple[str, dict[str, Any]], ...] = (
            (
                "quarantined",
                {"finished_at": later_at, "processed_count": 1, "quarantined_count": 1},
            ),
            (
                "failed-default-zero",
                {
                    "finished_at": later_at,
                    "status": "FAILED",
                    "reconciled": False,
                    "partition_complete": False,
                },
            ),
            (
                "reconciliation-failed",
                {
                    "finished_at": later_at,
                    "status": "RECONCILIATION_FAILED",
                    "processed_count": 1,
                    "reconciled": False,
                },
            ),
            (
                "running",
                {
                    "finished_at": None,
                    "status": "RUNNING",
                    "reconciled": False,
                    "partition_complete": False,
                },
            ),
        )
        # Another source kind is unrelated. Orders extraction dates, however,
        # are NOT affected-event-date bounds: updatedAt can hide an old order
        # beyond an unread prefix. The Root contract requires conservative
        # refusal even without this store's lineage (no selective waiver).
        unrelated_bad_scopes = (
            ("transaction", FORECAST_TARGET_DAY.isoformat()),
            ("transaction", FORECAST_PRIOR_DAY.isoformat()),
            ("orders", (FORECAST_TARGET_DAY + timedelta(days=1)).isoformat()),
            (
                "orders",
                f"{(FORECAST_TARGET_DAY + timedelta(days=1)).isoformat()}__"
                f"{(FORECAST_TARGET_DAY + timedelta(days=2)).isoformat()}",
            ),
            (
                "orders",
                f"{(FORECAST_FIRST_DAY - timedelta(days=3)).isoformat()}__"
                f"{(FORECAST_FIRST_DAY - timedelta(days=1)).isoformat()}",
            ),
        )
        for index, (source_kind, partition_key) in enumerate(unrelated_bad_scopes):
            with connection.transaction(force_rollback=True):
                _insert_run(
                    connection,
                    name=f"forecast-unrelated-bad:{index}",
                    source_kind=source_kind,
                    partition_key=partition_key,
                    finished_at=later_at,
                    processed_count=1,
                    quarantined_count=1,
                )
                if source_kind == "orders":
                    assert_target_refused("SOURCE_RUN_NOT_COMPLETE")
                else:
                    (unrelated_row,) = source.load(spec, bounds).rows
                    assert unrelated_row["date"] == FORECAST_TARGET_DAY
                    assert unrelated_row["label_maturity_time"] == (
                        loaded_row["label_maturity_time"]
                    )
        for day, run, reason in (
            (FORECAST_TARGET_DAY, target_run, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, prior_run, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            retained_r0 = _rows_as_dicts(
                connection,
                "SELECT status, partition_complete FROM data_plane.ingestion_runs "
                "WHERE run_id = %s",
                (run,),
            )
            assert retained_r0 == [{"status": "SUCCEEDED", "partition_complete": True}]
            later_keys = (
                day.isoformat(),
                f"{day.isoformat()}__{(day + timedelta(days=1)).isoformat()}",
                f"{(day - timedelta(days=3)).isoformat()}__{day.isoformat()}",
            )
            for partition_key in later_keys:
                for label, overrides in later_bad_runs:
                    with connection.transaction(force_rollback=True):
                        _insert_run(
                            connection,
                            name=f"forecast-later-bad:{partition_key}:{label}",
                            source_kind="orders",
                            partition_key=partition_key,
                            **overrides,
                        )
                        assert_target_refused(reason)

            # Lawful later rematerialization: a clean zero-new-row run reaching
            # EOF again keeps the day admitted on its original clocks, while a
            # clean bounded chunk that loads a later-inserted order keeps the
            # day out until a later EOF proves it, and only from that EOF on.
            with connection.transaction(force_rollback=True):
                _insert_run(
                    connection,
                    name=f"forecast-later-clean-eof:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=later_at,
                )
                (clean_row,) = source.load(spec, bounds).rows
                assert clean_row["label_maturity_time"] == loaded_row["label_maturity_time"]
                assert clean_row["feature_snapshot_time"] == (
                    loaded_row["feature_snapshot_time"]
                )
                assert clean_row["daily_net_revenue"] == pytest.approx(
                    loaded_row["daily_net_revenue"]
                )
            late_order_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=7), 6)
            with connection.transaction(force_rollback=True):
                late_chunk = _insert_run(
                    connection,
                    name=f"forecast-later-clean-chunk:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=later_at,
                    final_cursor="late-order-cursor",
                    processed_count=1,
                    valid_loaded=1,
                    partition_complete=False,
                )
                _insert_transaction(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    name=f"forecast-late-order:{day.isoformat()}",
                    event_time=_at(day, 21),
                    amount=28.0,
                    daily_runs={day: late_chunk},
                )
                assert_target_refused(reason)
                _insert_run(
                    connection,
                    name=f"forecast-later-clean-chunk-eof:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    resumed_from="late-order-cursor",
                    final_cursor="late-order-cursor",
                    started_at=later_at + timedelta(minutes=1),
                    finished_at=late_order_eof_at,
                )
                (late_order_row,) = source.load(spec, bounds).rows
                if day == FORECAST_TARGET_DAY:
                    assert late_order_row["daily_net_revenue"] == pytest.approx(
                        128.0 + 28.0
                    )
                    assert late_order_row["label_maturity_time"] == late_order_eof_at
                else:
                    assert late_order_row["rolling_mean_28"] == pytest.approx(
                        loaded_row["rolling_mean_28"] + 28.0 / 28.0
                    )
                    assert late_order_row["feature_snapshot_time"] == late_order_eof_at

        # The orders source reads every tenant and store of a partition in one
        # _id order and process_partition stops at its record bound. After the
        # full-day EOF R0, two orders of the day are inserted above the
        # checkpoint: another store's first, then this store's. A clean bounded
        # chunk R1 loads only the other store's order and stops before ours, so
        # this store gains no R1 lineage. R0 must stop proving the day for every
        # store until a later run of the partition reaches EOF, and only from
        # that EOF on -- whether it loads our remaining order or finds none.
        cross_chunk_at = _at(FORECAST_TARGET_DAY + timedelta(days=6), 6)
        cross_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=8), 6)
        other_stores = (("forecast", "cross-store"), ("forecast-other", "store"))
        for day, run, reason in (
            (FORECAST_TARGET_DAY, target_run, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, prior_run, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            for other_tenant, other_store in other_stores:
                for remaining_amount in (None, 42.0):
                    label = f"{day.isoformat()}:{other_tenant}:{other_store}:{remaining_amount}"
                    with connection.transaction(force_rollback=True):
                        other_tenant_id, other_store_id, _ = _insert_store(
                            connection,
                            tenant=other_tenant,
                            store=other_store,
                            opened_on=date(2024, 1, 1),
                        )
                        cross_chunk = _insert_run(
                            connection,
                            name=f"forecast-cross-store-chunk:{label}",
                            source_kind="orders",
                            partition_key=day.isoformat(),
                            finished_at=cross_chunk_at,
                            final_cursor="cross-store-cursor",
                            processed_count=1,
                            valid_loaded=1,
                            partition_complete=False,
                        )
                        _insert_transaction(
                            connection,
                            tenant_id=other_tenant_id,
                            store_id=other_store_id,
                            name=f"forecast-cross-store-order:{label}",
                            event_time=_at(day, 20),
                            amount=11.0,
                            daily_runs={day: cross_chunk},
                        )
                        assert _rows_as_dicts(
                            connection,
                            "SELECT run_id, status, partition_complete "
                            "FROM data_plane.ingestion_runs WHERE run_id = %s",
                            (run,),
                        ) == [{"run_id": run, "status": "SUCCEEDED", "partition_complete": True}]
                        assert_target_refused(reason)

                        cross_eof = _insert_run(
                            connection,
                            name=f"forecast-cross-store-eof:{label}",
                            source_kind="orders",
                            partition_key=day.isoformat(),
                            resumed_from="cross-store-cursor",
                            final_cursor="remaining-cursor" if remaining_amount else "cross-store-cursor",
                            started_at=cross_chunk_at + timedelta(minutes=1),
                            finished_at=cross_eof_at,
                            processed_count=0 if remaining_amount is None else 1,
                            valid_loaded=0 if remaining_amount is None else 1,
                        )
                        if remaining_amount is not None:
                            _insert_transaction(
                                connection,
                                tenant_id=tenant_id,
                                store_id=store_id,
                                name=f"forecast-cross-store-remaining:{label}",
                                event_time=_at(day, 21),
                                amount=remaining_amount,
                                daily_runs={day: cross_eof},
                            )
                        added = remaining_amount or 0.0
                        (cross_row,) = source.load(spec, bounds).rows
                        assert cross_row["date"] == FORECAST_TARGET_DAY
                        assert cross_row["tenant_id"] == tenant_id
                        assert cross_row["store_id"] == store_id
                        if day == FORECAST_TARGET_DAY:
                            assert cross_row["daily_net_revenue"] == pytest.approx(
                                128.0 + added
                            )
                            assert cross_row["label_maturity_time"] == cross_eof_at
                            assert cross_row["feature_snapshot_time"] == cross_eof_at
                        else:
                            assert cross_row["rolling_mean_28"] == pytest.approx(
                                loaded_row["rolling_mean_28"] + added / 28.0
                            )
                            assert cross_row["label_maturity_time"] == (
                                loaded_row["label_maturity_time"]
                            )
                            assert cross_row["feature_snapshot_time"] == cross_eof_at

            # Other source kinds leave the proof intact. An earlier bounded
            # same-day chunk needs a matching cursor suffix to R0; another
            # orders extraction date alone cannot prove an unrelated tail.
            earlier_chunk_end = _at(day + timedelta(days=1), 0) + timedelta(minutes=1)
            unrelated_chunks = (
                ("transaction", day.isoformat(), cross_chunk_at),
                ("orders", (FORECAST_TARGET_DAY + timedelta(days=1)).isoformat(), cross_chunk_at),
                (
                    "orders",
                    f"{(FORECAST_FIRST_DAY - timedelta(days=3)).isoformat()}__"
                    f"{(FORECAST_FIRST_DAY - timedelta(days=1)).isoformat()}",
                    cross_chunk_at,
                ),
                ("orders", day.isoformat(), earlier_chunk_end),
            )
            for index, (source_kind, partition_key, finished_at) in enumerate(
                unrelated_chunks
            ):
                with connection.transaction(force_rollback=True):
                    _insert_run(
                        connection,
                        name=f"forecast-unrelated-chunk:{day.isoformat()}:{index}",
                        source_kind=source_kind,
                        partition_key=partition_key,
                        finished_at=finished_at,
                        processed_count=1,
                        valid_loaded=1,
                        partition_complete=False,
                        final_cursor="earlier-chunk-cursor",
                    )
                    if source_kind == "orders" and partition_key != day.isoformat():
                        assert_target_refused("SOURCE_RUN_NOT_COMPLETE")
                        continue
                    if source_kind == "orders":
                        connection.execute(
                            "UPDATE data_plane.ingestion_runs SET resumed_from = %s, "
                            "started_at = %s WHERE run_id = %s",
                            ("earlier-chunk-cursor", earlier_chunk_end + timedelta(seconds=1), run),
                        )
                    (unrelated_chunk_row,) = source.load(spec, bounds).rows
                    assert unrelated_chunk_row["label_maturity_time"] == (
                        loaded_row["label_maturity_time"]
                    )
                    assert unrelated_chunk_row["feature_snapshot_time"] == (
                        loaded_row["feature_snapshot_time"]
                    )

        # product_ops.data_platform.backfill._windows accepts sub-day timestamps
        # (e.g. 12:00..00:00, omitting a 09:00 order while loading a 15:00 order)
        # yet emits the same 'YYYY-MM-DD__YYYY-MM-DD' label as a full-day read.
        # Its persisted afternoon bounds cannot prove full-day completeness for
        # the target or any prior day. Backfills with absent bounds likewise
        # cannot substitute for actual coverage, including after a partial run.
        recovery_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=4), 6)
        for day, run, reason in (
            (FORECAST_TARGET_DAY, target_run, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, prior_run, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            (afternoon_window,) = _windows(
                _at(day, 12),
                _at(day + timedelta(days=1), 0),
                partition_days=1,
                max_partitions=1,
            )
            assert afternoon_window.partition_key == (
                f"{day.isoformat()}__{(day + timedelta(days=1)).isoformat()}"
            )
            assert not (
                afternoon_window.start <= _at(day, 9) < afternoon_window.end
            )
            assert afternoon_window.start <= _at(day, 15) < afternoon_window.end

            with connection.transaction(force_rollback=True):
                afternoon_run = _insert_run(
                    connection,
                    name=f"forecast-afternoon-backfill:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=afternoon_window.partition_key,
                    window=afternoon_window,
                    finished_at=_at(day + timedelta(days=1), 1),
                    processed_count=1,
                    valid_loaded=1,
                )
                txn_id = _id(f"transaction:forecast:{day.isoformat()}")
                connection.execute(
                    """
                    UPDATE core.transactions
                    SET event_time = %s,
                        observation_time = %s,
                        ingested_at = %s
                    WHERE transaction_id = %s
                    """,
                    (
                        _at(day, 15),
                        _at(day, 16),
                        _at(day, 17),
                        txn_id,
                    ),
                )
                connection.execute(
                    "UPDATE data_plane.canonical_lineage SET run_id = %s WHERE canonical_id = %s",
                    (afternoon_run, txn_id),
                )
                connection.execute(
                    "DELETE FROM data_plane.ingestion_runs WHERE run_id = %s",
                    (run,),
                )
                assert_target_refused(reason)

                # Once a canonical full-day 'YYYY-MM-DD' order partition reads
                # [00:00, 24:00), loads the omitted 09:00 morning order, and
                # reaches EOF after the afternoon backfill run, the full day is
                # proven and its complete revenue/feature value is admitted.
                full_day_run = _insert_run(
                    connection,
                    name=f"forecast-full-day-after-backfill:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=recovery_eof_at,
                    processed_count=2,
                    valid_loaded=2,
                )
                _insert_transaction(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    name=f"forecast-morning:{day.isoformat()}",
                    event_time=_at(day, 9),
                    amount=56.0,
                    daily_runs={day: full_day_run},
                )
                (recovered_row,) = source.load(spec, bounds).rows
                assert recovered_row["date"] == FORECAST_TARGET_DAY
                if day == FORECAST_TARGET_DAY:
                    assert recovered_row["daily_net_revenue"] == pytest.approx(
                        128.0 + 56.0
                    )
                    assert recovered_row["label_maturity_time"] == recovery_eof_at
                else:
                    assert recovered_row["rolling_mean_28"] == pytest.approx(
                        loaded_row["rolling_mean_28"] + 56.0 / 28.0
                    )
                    assert recovered_row["feature_snapshot_time"] == recovery_eof_at

            multi_day_backfill_key = (
                f"{(day - timedelta(days=3)).isoformat()}__"
                f"{(day + timedelta(days=1)).isoformat()}"
            )
            for backfill_key in (
                afternoon_window.partition_key,
                multi_day_backfill_key,
            ):
                with connection.transaction(force_rollback=True):
                    _set_run(connection, run, "partition_complete = FALSE")
                    _insert_run(
                        connection,
                        name=f"forecast-backfill-eof:{day.isoformat()}:{backfill_key}",
                        source_kind="orders",
                        partition_key=backfill_key,
                        finished_at=recovery_eof_at,
                        processed_count=1,
                        valid_loaded=1,
                    )
                    assert_target_refused(reason)

        # Authority promotion: a transaction first projected by a clean
        # 'transaction' run remains non-authoritative until 'orders' promotes
        # data_plane.transaction_authority, and once promoted by a clean
        # full-day 'orders' run it is admitted even though canonical_lineage
        # retains the earlier 'transaction' snapshot row.
        promotion_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=4), 18)
        for day, run, reason in (
            (FORECAST_TARGET_DAY, target_run, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, prior_run, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            txn_id = _id(f"transaction:forecast:{day.isoformat()}")
            orders_snapshot_id = _id(f"snapshot:forecast:{day.isoformat()}")
            initial_txn_name = f"forecast-initial-transaction:{day.isoformat()}"
            initial_txn_snapshot_id = _id(f"snapshot:{initial_txn_name}")

            # Current non-authoritative 'transaction' ownership on an additional
            # same-day row must reject the day rather than be silently omitted
            # from the day's revenue sum.
            with connection.transaction(force_rollback=True):
                extra_txn_run = _insert_run(
                    connection,
                    name=f"forecast-unpromoted-extra-run:{day.isoformat()}",
                    source_kind="transaction",
                    partition_key=day.isoformat(),
                    finished_at=_at(day, 20),
                    processed_count=1,
                    valid_loaded=1,
                )
                extra_txn_name = f"forecast-unpromoted-extra:{day.isoformat()}"
                extra_txn_id = _id(f"transaction:{extra_txn_name}")
                connection.execute(
                    """
                    INSERT INTO core.transactions (
                        transaction_id, store_id, event_time, observation_time,
                        ingested_at, net_amount, currency, transaction_status
                    ) VALUES (%s, %s, %s, %s, %s, 19, 'TWD', 'succeeded')
                    """,
                    (
                        extra_txn_id,
                        store_id,
                        _at(day, 14),
                        _at(day, 15),
                        _at(day, 16),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO data_plane.transaction_authority (
                        transaction_id, source_kind, source_snapshot_id
                    ) VALUES (%s, 'transaction', %s)
                    """,
                    (extra_txn_id, _id(f"snapshot:{extra_txn_name}")),
                )
                _insert_lineage(
                    connection,
                    name=extra_txn_name,
                    run_id=extra_txn_run,
                    tenant_id=tenant_id,
                    table="core.transactions",
                    entity_id=extra_txn_id,
                    projected_at=_at(day, 17),
                )
                assert_target_refused(reason)

            with connection.transaction(force_rollback=True):
                initial_txn_run = _insert_run(
                    connection,
                    name=f"forecast-initial-transaction-run:{day.isoformat()}",
                    source_kind="transaction",
                    partition_key=day.isoformat(),
                    finished_at=_at(day, 18),
                    processed_count=1,
                    valid_loaded=1,
                )
                # Step 1: before 'orders' promotion, the row is owned by the
                # 'transaction' source and only has the 'transaction' lineage.
                connection.execute(
                    "DELETE FROM data_plane.canonical_lineage WHERE canonical_id = %s",
                    (txn_id,),
                )
                connection.execute(
                    "DELETE FROM data_plane.ingestion_runs WHERE run_id = %s",
                    (run,),
                )
                connection.execute(
                    """
                    UPDATE data_plane.transaction_authority
                    SET source_kind = 'transaction',
                        source_snapshot_id = %s
                    WHERE transaction_id = %s
                    """,
                    (initial_txn_snapshot_id, txn_id),
                )
                _insert_lineage(
                    connection,
                    name=initial_txn_name,
                    run_id=initial_txn_run,
                    tenant_id=tenant_id,
                    table="core.transactions",
                    entity_id=txn_id,
                    projected_at=_at(day, 17),
                )
                assert_target_refused(reason)

                # Even if a full-day 'orders' run exists on that date, the row
                # remains rejected until 'orders' actually promotes authority
                # and projects its authoritative lineage snapshot.
                promoting_orders_run = _insert_run(
                    connection,
                    name=f"forecast-promoting-orders-run:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=promotion_eof_at,
                    processed_count=1,
                    valid_loaded=1,
                )
                assert_target_refused(reason)

                # Claiming 'orders' authority while pointing at the 'transaction'
                # snapshot must still fail closed.
                connection.execute(
                    """
                    UPDATE data_plane.transaction_authority
                    SET source_kind = 'orders',
                        source_snapshot_id = %s
                    WHERE transaction_id = %s
                    """,
                    (initial_txn_snapshot_id, txn_id),
                )
                assert_target_refused(reason)

                # Step 2: the full-day 'orders' run loads the matching orderId,
                # updates core.transactions, promotes transaction_authority to
                # the 'orders' snapshot, and appends the 'orders' lineage row
                # while retaining the earlier 'transaction' lineage row.
                connection.execute(
                    """
                    UPDATE core.transactions
                    SET net_amount = net_amount + 35,
                        observation_time = %s,
                        ingested_at = %s
                    WHERE transaction_id = %s
                    """,
                    (_at(day, 19), _at(day, 20), txn_id),
                )
                connection.execute(
                    """
                    UPDATE data_plane.transaction_authority
                    SET source_kind = 'orders',
                        source_snapshot_id = %s
                    WHERE transaction_id = %s
                    """,
                    (orders_snapshot_id, txn_id),
                )
                _insert_lineage(
                    connection,
                    name=f"forecast:{day.isoformat()}",
                    run_id=promoting_orders_run,
                    tenant_id=tenant_id,
                    table="core.transactions",
                    entity_id=txn_id,
                    projected_at=_at(day, 21),
                )

                promoted_view_row = _forecast_rows(connection, tenant_id, store_id)[
                    FORECAST_TARGET_DAY
                ]
                assert promoted_view_row["is_training_eligible"] is True
                assert promoted_view_row["exclusion_reason"] is None
                assert str(initial_txn_snapshot_id) in promoted_view_row["source_snapshot_ids"]
                assert str(orders_snapshot_id) in promoted_view_row["source_snapshot_ids"]

                (promoted_row,) = source.load(spec, bounds).rows
                assert promoted_row["date"] == FORECAST_TARGET_DAY
                assert str(initial_txn_snapshot_id) in promoted_row["source_snapshot_ids"]
                assert str(orders_snapshot_id) in promoted_row["source_snapshot_ids"]
                if day == FORECAST_TARGET_DAY:
                    assert promoted_row["daily_net_revenue"] == pytest.approx(128.0 + 35.0)
                    assert promoted_row["label_maturity_time"] == promotion_eof_at
                else:
                    assert promoted_row["rolling_mean_28"] == pytest.approx(
                        loaded_row["rolling_mean_28"] + 35.0 / 28.0
                    )
                    assert promoted_row["feature_snapshot_time"] == promotion_eof_at

                # Retained historical lineage still enforces run integrity: if
                # the earlier 'transaction' run was unreconciled or quarantined,
                # promotion does not mask the broken lineage run.
                _set_run(connection, initial_txn_run, "reconciled = FALSE")
                assert_target_refused(reason)

        # Late completion of one prior day moves the feature clock of exactly
        # the rows whose 28-day window contains that day.
        prior_eof_at = _at(FORECAST_TARGET_DAY + timedelta(days=5), 6)
        with connection.transaction(force_rollback=True):
            _set_run(connection, prior_run, "partition_complete = FALSE")
            assert_target_refused("PRIOR_SOURCE_NOT_COMPLETE")
            _insert_run(
                connection,
                name="forecast-prior-resume-eof",
                resumed_from=f"forecast-cursor:{FORECAST_PRIOR_DAY.isoformat()}",
                source_kind="orders",
                partition_key=FORECAST_PRIOR_DAY.isoformat(),
                finished_at=prior_eof_at,
            )
            late = _forecast_rows(connection, tenant_id, store_id)
            assert late[FORECAST_PRIOR_DAY]["label_maturity_time"] == prior_eof_at
            target = late[FORECAST_TARGET_DAY]
            assert target["is_training_eligible"] is True
            assert target["label_maturity_time"] == baseline[FORECAST_TARGET_DAY][
                "label_maturity_time"
            ]
            assert target["feature_snapshot_time"] == prior_eof_at
            assert target["prediction_origin_time"] == prior_eof_at + timedelta(microseconds=1)
            for day, row in late.items():
                if day < FORECAST_PRIOR_DAY:
                    assert row["feature_snapshot_time"] == baseline[day]["feature_snapshot_time"]
                else:
                    assert row["feature_snapshot_time"] == prior_eof_at
            (late_row,) = source.load(spec, bounds).rows
            assert late_row["feature_snapshot_time"] == prior_eof_at

        # A mature target whose 28-day prior feature window only reaches EOF in
        # the future (relative to PostgreSQL CURRENT_TIMESTAMP) must be refused
        # with PRIOR_FEATURE_NOT_MATURE, while keeping real clocks and lineage.
        db_now = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        with connection.transaction(force_rollback=True):
            _set_run(connection, prior_run, "partition_complete = FALSE")
            assert_target_refused("PRIOR_SOURCE_NOT_COMPLETE")
            future_prior_eof_at = db_now + timedelta(days=1)
            _insert_run(
                connection,
                name="forecast-prior-future-eof",
                resumed_from=f"forecast-cursor:{FORECAST_PRIOR_DAY.isoformat()}",
                source_kind="orders",
                partition_key=FORECAST_PRIOR_DAY.isoformat(),
                started_at=future_prior_eof_at - timedelta(minutes=1),
                finished_at=future_prior_eof_at,
            )
            future = _forecast_rows(connection, tenant_id, store_id)
            assert future[FORECAST_PRIOR_DAY]["label_maturity_time"] == future_prior_eof_at
            future_target = future[FORECAST_TARGET_DAY]
            assert (
                future_target["label_maturity_time"]
                == baseline[FORECAST_TARGET_DAY]["label_maturity_time"]
            )
            assert future_target["label_maturity_time"] <= db_now
            assert future_target["feature_snapshot_time"] == future_prior_eof_at
            assert future_target["prediction_origin_time"] == (
                future_prior_eof_at + timedelta(microseconds=1)
            )
            assert (
                future_target["source_snapshot_ids"]
                == baseline[FORECAST_TARGET_DAY]["source_snapshot_ids"]
            )
            assert future_target["is_training_eligible"] is False
            assert future_target["exclusion_reason"] == "PRIOR_FEATURE_NOT_MATURE"
            future_inventory = source.inventory(spec)
            assert future_inventory.eligible_row_count == 0
            assert future_inventory.labeled_row_count == 0
            assert future_inventory.total_row_count == len(future)
            assert future_inventory.ineligible_row_count == len(future)
            assert future_inventory.unknown_eligibility_row_count == 0
            assert future_inventory.eligible_unlabeled_row_count == 0
            assert future_inventory.ready is False
            assert_target_refused("PRIOR_FEATURE_NOT_MATURE")

            # When a second healthy store has an eligible mature window, the
            # loader must admit only that store and still exclude the store
            # whose prior features are not yet mature.
            with connection.transaction(force_rollback=True):
                healthy_tenant_id, healthy_store_id, _ = _insert_store(
                    connection,
                    tenant="forecast-healthy",
                    store="store",
                    opened_on=date(2024, 1, 1),
                )
                healthy_first_day = FORECAST_FIRST_DAY - timedelta(days=30)
                healthy_target_day = healthy_first_day + timedelta(days=28)
                healthy_daily_runs: dict[date, UUID] = {}
                for offset in range(29):
                    day = healthy_first_day + timedelta(days=offset)
                    closed_at = _at(day + timedelta(days=1), 0)
                    healthy_daily_runs[day] = _insert_run(
                        connection,
                        name=f"forecast-healthy-orders:{day.isoformat()}",
                        source_kind="orders",
                        partition_key=day.isoformat(),
                        started_at=closed_at,
                        finished_at=closed_at + timedelta(minutes=2),
                        processed_count=1,
                        valid_loaded=1,
                        final_cursor=f"forecast-healthy-cursor:{day.isoformat()}",
                    )
                    _insert_transaction(
                        connection,
                        tenant_id=healthy_tenant_id,
                        store_id=healthy_store_id,
                        name=f"forecast-healthy:{day.isoformat()}",
                        event_time=_at(day, 10),
                        amount=200.0 + offset,
                        daily_runs=healthy_daily_runs,
                    )
                healthy_inventory = source.inventory(spec)
                # Loadable, but these runs recorded no digests to measure.
                assert healthy_inventory.loadable is True
                assert healthy_inventory.ready is False
                assert healthy_inventory.quality_measured_row_count == 0
                assert healthy_inventory.blocked_reason == "MODEL_READY_QUALITY_UNMEASURED"
                assert healthy_inventory.eligible_row_count == 1
                assert healthy_inventory.total_row_count == len(future) + 29
                assert healthy_inventory.ineligible_row_count == len(future) + 28
                assert healthy_inventory.unknown_eligibility_row_count == 0
                assert healthy_inventory.eligible_unlabeled_row_count == 0
                multi_bounds = DataBounds(
                    _at(healthy_first_day, 0),
                    _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
                    10,
                )
                loaded_multi = source.load(spec, multi_bounds)
                assert [
                    (row["store_id"], row["date"]) for row in loaded_multi.rows
                ] == [(healthy_store_id, healthy_target_day)]

            # Target label immaturity remains higher priority than prior feature
            # immaturity when both target and prior EOFs are in the future.
            _set_run(connection, target_run, "partition_complete = FALSE")
            future_target_eof_at = db_now + timedelta(days=2)
            _insert_run(
                connection,
                name="forecast-target-future-eof",
                resumed_from=f"forecast-cursor:{FORECAST_TARGET_DAY.isoformat()}",
                source_kind="orders",
                partition_key=FORECAST_TARGET_DAY.isoformat(),
                started_at=future_target_eof_at - timedelta(minutes=1),
                finished_at=future_target_eof_at,
            )
            assert_target_refused("LABEL_NOT_MATURE")

        assert _forecast_rows(connection, tenant_id, store_id) == baseline


@pytest.mark.parametrize("scope", ("target", "prior", "all"))
@pytest.mark.parametrize("eof_rows", (None, 0, 1), ids=("unpaged", "empty-eof", "row-eof"))
def test_postgresql_forecast_full_day_cli_backfills_prove_target_and_prior_days(
    intake_blank_db, scope: str, eof_rows: int | None,
) -> None:
    """Use the original CLI windows with the installed SQL and original loader.

    Only synthetic durable run/lineage states are seeded, not a source import.
    No scheduled daily-key proof remains for the replaced days. Earlier clean
    chunks stay partial; only their matching real EOF can admit the full day.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0), _at(FORECAST_TARGET_DAY + timedelta(days=1), 0), 10,
    )
    windows = _windows(bounds.start, bounds.end, partition_days=1, max_partitions=29)
    assert len(windows) == 29
    selected = [window for window in windows if scope == "all" or window.start.date() == (
        FORECAST_TARGET_DAY if scope == "target" else FORECAST_PRIOR_DAY
    )]
    reason = "PRIOR_SOURCE_NOT_COMPLETE" if scope == "prior" else "SOURCE_RUN_NOT_COMPLETE"
    eof_start = _at(FORECAST_TARGET_DAY + timedelta(days=3), 4)
    eof_end = eof_start + timedelta(hours=1)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        digest = hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest()
        assert installed["sql_sha256"] == installed["forecast"]["installer_sha256"] == digest
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        before = _forecast_rows(connection, tenant_id, store_id)
        for window in selected:
            day = window.start.date()
            assert window.partition_key == f"{day}__{day + timedelta(days=1)}"
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET partition_key = %s, "
                "window_start = %s, window_end = %s, partition_complete = %s WHERE run_id = %s",
                (window.partition_key, window.start, window.end, eof_rows is None, runs[day]),
            )
        if eof_rows is not None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        snapshots = set(baseline.rows[0]["source_snapshot_ids"])
        proof_runs = []
        for window in selected:
            day = window.start.date()
            run = runs[day]
            if eof_rows is not None:
                cursor = f"forecast-cursor:{day}"
                run = _insert_run(
                    connection, name=f"full-day-cli-eof:{day}", source_kind="orders",
                    partition_key=window.partition_key, window=window,
                    resumed_from=cursor, final_cursor=f"full-day-cli-tail:{day}" if eof_rows else cursor,
                    started_at=eof_start, finished_at=eof_end,
                    processed_count=eof_rows, valid_loaded=eof_rows,
                )
                if eof_rows:
                    name = f"full-day-cli-tail:{day}"
                    txn = _insert_transaction(
                        connection, tenant_id=tenant_id, store_id=store_id, name=name,
                        event_time=_at(day, 11), amount=7, daily_runs={day: run},
                    )
                    connection.execute(
                        "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                        "WHERE transaction_id = %s", (eof_start, eof_start, txn),
                    )
                    connection.execute(
                        "UPDATE data_plane.canonical_lineage SET projected_at = %s "
                        "WHERE canonical_id = %s", (eof_start, txn),
                    )
                    snapshots.add(str(_id(f"snapshot:{name}")))
                assert connection.execute(
                    "SELECT partition_complete FROM data_plane.ingestion_runs WHERE run_id = %s",
                    (runs[day],),
                ).fetchone() == (False,)
            proof_runs.append(run)
            assert connection.execute(
                "SELECT count(*) FROM data_plane.ingestion_runs WHERE source_kind = 'orders' "
                "AND partition_key = %s", (day.isoformat(),),
            ).fetchone() == (0,)

        loaded = source.load(spec, bounds)
        expected_fingerprint = hashlib.sha256(
            (f"{spec.relation}|{','.join(spec.required_columns)}|"
             f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}").encode()
        ).hexdigest()
        assert loaded.query_sha256 == baseline.query_sha256 == expected_fingerprint
        assert loaded.bounds == bounds
        assert loaded.relation == spec.relation
        (row,) = loaded.rows
        assert (row["tenant_id"], row["store_id"], row["date"]) == (
            tenant_id, store_id, FORECAST_TARGET_DAY,
        )
        assert row["view_version"] == spec.expected_view_version
        assert set(row["source_snapshot_ids"]) == snapshots
        added = 7 if eof_rows else 0
        assert row["daily_net_revenue"] == pytest.approx(
            baseline.rows[0]["daily_net_revenue"] + (added if scope != "prior" else 0)
        )
        prior_days = sum(window.start.date() < FORECAST_TARGET_DAY for window in selected)
        assert row["rolling_mean_28"] == pytest.approx(
            baseline.rows[0]["rolling_mean_28"] + added * prior_days / 28
        )
        expected_clock = eof_end if eof_rows is not None else baseline.rows[0]["feature_snapshot_time"]
        assert row["feature_snapshot_time"] == expected_clock
        assert row["prediction_origin_time"] == expected_clock + timedelta(microseconds=1)
        assert row["label_maturity_time"] == (
            eof_end if eof_rows is not None and scope != "prior" else baseline.rows[0]["label_maturity_time"]
        )
        if eof_rows is not None:
            assert expected_clock > before[FORECAST_TARGET_DAY]["feature_snapshot_time"]
            assert all(
                _forecast_rows(connection, tenant_id, store_id)[window.start.date()]["label_maturity_time"]
                == eof_end for window in selected
            )

        # Keep the identical CLI label and (for paged work) the intact cursor
        # chain. A fully settled sub-day extraction is still not day coverage.
        window = selected[-1]
        day = window.start.date()
        scoped_runs = [runs[day], proof_runs[-1]]
        for start, end in (
            (_at(day, 12), window.end), (window.start, _at(day, 12)), (None, None),
        ):
            with connection.transaction(force_rollback=True):
                connection.execute(
                    "UPDATE data_plane.ingestion_runs SET window_start = %s, window_end = %s "
                    "WHERE run_id = ANY(%s)", (start, end, scoped_runs),
                )
                assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
                with pytest.raises(ModelReadyDataError, match="not trainable"):
                    source.load(spec, bounds)


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
@pytest.mark.parametrize("paged", (False, True))
def test_postgresql_forecast_legacy_bounds_need_a_genuine_covering_reread(
    intake_blank_db, day: date, paged: bool,
) -> None:
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0), _at(FORECAST_TARGET_DAY + timedelta(days=1), 0), 10,
    )
    reason = "SOURCE_RUN_NOT_COMPLETE" if day == FORECAST_TARGET_DAY else "PRIOR_SOURCE_NOT_COMPLETE"
    retry_start = _at(FORECAST_TARGET_DAY + timedelta(days=4), 4)
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        # Additive installation does not fabricate timestamps for legacy rows.
        _set_run(connection, runs[day], "window_start = NULL, window_end = NULL")
        assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
        with pytest.raises(ModelReadyDataError, match="not trainable"):
            source.load(spec, bounds)
        # A known-window suffix cannot link to this unproven old scope.
        with connection.transaction(force_rollback=True):
            _insert_run(
                connection, name="legacy-unproven-suffix", source_kind="orders",
                partition_key=day.isoformat(), started_at=retry_start,
                finished_at=retry_start + timedelta(hours=1),
                resumed_from=f"forecast-cursor:{day.isoformat()}",
                final_cursor=f"forecast-cursor:{day.isoformat()}",
            )
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)
        # A fresh actual covering read from the beginning may account for old
        # clean work. It may itself be bounded and then genuinely resume to EOF.
        retry = _insert_run(
            connection, name="legacy-covering-root", source_kind="orders",
            partition_key=day.isoformat(), started_at=retry_start,
            finished_at=retry_start + timedelta(hours=1),
            partition_complete=not paged, final_cursor="legacy-new-prefix",
            processed_count=1, valid_loaded=1,
        )
        other_id, other_store, _ = _insert_store(
            connection, tenant="legacy-covering-other", store="store", opened_on=date(2024, 1, 1),
        )
        _insert_transaction(
            connection, tenant_id=other_id, store_id=other_store, name="legacy-new-prefix",
            event_time=_at(day, 12), amount=9, daily_runs={day: retry},
        )
        eof_at = retry_start + timedelta(hours=1)
        if paged:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            _insert_run(
                connection, name="legacy-covering-eof", source_kind="orders",
                partition_key=day.isoformat(), started_at=retry_start + timedelta(hours=2),
                finished_at=retry_start + timedelta(hours=3),
                resumed_from="legacy-new-prefix", final_cursor="legacy-new-prefix",
            )
            eof_at = retry_start + timedelta(hours=3)
        loaded = source.load(spec, bounds)
        assert loaded.bounds == bounds
        assert loaded.relation == baseline.relation == spec.relation
        assert loaded.query_sha256 == baseline.query_sha256
        (row,) = loaded.rows
        assert (row["tenant_id"], row["store_id"]) == (tenant_id, store_id)
        assert row["view_version"] == spec.expected_view_version
        assert row["daily_net_revenue"] == baseline.rows[0]["daily_net_revenue"]
        assert row["rolling_mean_28"] == baseline.rows[0]["rolling_mean_28"]
        assert row["source_snapshot_ids"] == baseline.rows[0]["source_snapshot_ids"]
        assert row["feature_snapshot_time"] == eof_at
        assert row["prediction_origin_time"] == eof_at + timedelta(microseconds=1)
        assert row["label_maturity_time"] == (
            eof_at if day == FORECAST_TARGET_DAY else baseline.rows[0]["label_maturity_time"]
        )
        assert connection.execute(
            "SELECT window_start, window_end FROM data_plane.ingestion_runs WHERE run_id = %s",
            (runs[day],),
        ).fetchone() == (None, None)


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
@pytest.mark.parametrize("overlaps_day", (False, True))
@pytest.mark.parametrize("contributes", (False, True))
def test_postgresql_forecast_actual_windows_cannot_alias_and_overlaps_can_settle(
    intake_blank_db, day: date, overlaps_day: bool, contributes: bool,
) -> None:
    """Original installer -> loader, synthetic durable extraction states.

    A and B have the very same CLI label but distinct actual time predicates.
    B's lawful empty EOF cannot settle A's unread tail, even with equal cursors.
    Genuine A continuation can; if A overlaps D, retain D's independent daily
    coverage instead of demanding another no-resume daily reread.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0), _at(FORECAST_TARGET_DAY + timedelta(days=1), 0), 10,
    )
    extraction_day = day if overlaps_day else FORECAST_TARGET_DAY + timedelta(days=3)
    (window_a,) = _windows(
        _at(extraction_day, 4), _at(extraction_day, 8), partition_days=1, max_partitions=1,
    )
    (window_b,) = _windows(
        _at(extraction_day, 10), _at(extraction_day, 12), partition_days=1, max_partitions=1,
    )
    assert window_a.partition_key == window_b.partition_key
    assert window_a != window_b
    work_day = FORECAST_TARGET_DAY + timedelta(days=4)
    partial_start, partial_end = _at(work_day, 12), _at(work_day, 13)
    eof_start, eof_end = _at(work_day, 15), _at(work_day, 16)
    cursor = "000000000000000000000001"
    known_reason = "SOURCE_RUN_NOT_COMPLETE" if day == FORECAST_TARGET_DAY else "PRIOR_SOURCE_NOT_COMPLETE"
    reason = known_reason if contributes or overlaps_day else "SOURCE_RUN_NOT_COMPLETE"
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        other_tenant, other_store, _ = _insert_store(
            connection, tenant="actual-window-other", store="prefix", opened_on=date(2024, 1, 1),
        )
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == hashlib.sha256(
            MODEL_READY_SQL_PATH.read_bytes()
        ).hexdigest()
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        partial = _insert_run(
            connection, name="actual-window-prefix", source_kind="orders",
            partition_key=window_a.partition_key, window=window_a,
            started_at=partial_start, finished_at=partial_end,
            processed_count=1, valid_loaded=1, final_cursor=cursor, partition_complete=False,
        )
        added_snapshot = str(_id("snapshot:actual-window-correction"))
        if contributes:
            txn_id = _id(f"transaction:forecast:{day.isoformat()}")
            _insert_lineage(
                connection, name="actual-window-correction", run_id=partial,
                tenant_id=tenant_id, table="core.transactions", entity_id=txn_id,
                projected_at=partial_start,
            )
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET source_id = %s WHERE source_snapshot_id = %s",
                (f"forecast:{day.isoformat()}", added_snapshot),
            )
            connection.execute(
                "UPDATE data_plane.transaction_authority SET source_snapshot_id = %s WHERE transaction_id = %s",
                (added_snapshot, txn_id),
            )
            connection.execute(
                "UPDATE core.transactions SET net_amount = net_amount + 30, "
                "observation_time = %s, ingested_at = %s WHERE transaction_id = %s",
                (partial_start, partial_start, txn_id),
            )
        else:
            _insert_transaction(
                connection, tenant_id=other_tenant, store_id=other_store,
                name="actual-window-other-prefix", event_time=_at(extraction_day, 5),
                amount=19, daily_runs={extraction_day: partial},
            )

        def assert_refused() -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        assert_refused()
        # Actual new writer starts B without A's checkpoint. Also refuse a
        # synthetic same-cursor B: labels/cursors still cannot replace bounds.
        for resumed in (None, cursor):
            with connection.transaction(force_rollback=True):
                _insert_run(
                    connection, name="actual-window-alias-eof", source_kind="orders",
                    partition_key=window_b.partition_key, window=window_b,
                    started_at=_at(work_day, 14), finished_at=_at(work_day, 14) + timedelta(minutes=1),
                    resumed_from=resumed, final_cursor=resumed,
                )
                assert_refused()
        eof = _insert_run(
            connection, name="actual-window-real-empty-eof", source_kind="orders",
            partition_key=window_a.partition_key, window=window_a,
            started_at=eof_start, finished_at=eof_end, resumed_from=cursor, final_cursor=cursor,
        )
        # No extra whole-day reread was added; the original full-day EOF stays.
        assert connection.execute(
            "SELECT count(*) FROM data_plane.ingestion_runs WHERE source_kind = 'orders' "
            "AND partition_key = %s", (day.isoformat(),),
        ).fetchone() == (1,)
        loaded = source.load(spec, bounds)
        expected_fingerprint = hashlib.sha256(
            (f"{spec.relation}|{','.join(spec.required_columns)}|"
             f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}").encode()
        ).hexdigest()
        assert loaded.query_sha256 == baseline.query_sha256 == expected_fingerprint
        assert loaded.bounds == bounds
        assert loaded.relation == spec.relation
        (row,) = loaded.rows
        assert (row["tenant_id"], row["store_id"], row["date"]) == (tenant_id, store_id, FORECAST_TARGET_DAY)
        assert row["view_version"] == spec.expected_view_version
        changed_clock = contributes or overlaps_day
        clock = eof_end if changed_clock else baseline.rows[0]["feature_snapshot_time"]
        assert row["feature_snapshot_time"] == clock
        assert row["prediction_origin_time"] == clock + timedelta(microseconds=1)
        assert row["label_maturity_time"] == (
            eof_end if changed_clock and day == FORECAST_TARGET_DAY
            else baseline.rows[0]["label_maturity_time"]
        )
        assert row["daily_net_revenue"] == pytest.approx(
            baseline.rows[0]["daily_net_revenue"] + (30 if contributes and day == FORECAST_TARGET_DAY else 0)
        )
        assert row["rolling_mean_28"] == pytest.approx(
            baseline.rows[0]["rolling_mean_28"] + (30 / 28 if contributes and day == FORECAST_PRIOR_DAY else 0)
        )
        assert set(row["source_snapshot_ids"]) == (
            set(baseline.rows[0]["source_snapshot_ids"]) | ({added_snapshot} if contributes else set())
        )
        for assignment in (
            f"window_start = '{window_b.start.isoformat()}', window_end = '{window_b.end.isoformat()}'",
            "window_start = NULL, window_end = NULL", "resumed_from = 'wrong-cursor'",
            "source_database = 'another_source'", "reconciled = FALSE",
            "partition_complete = FALSE",
            f"started_at = '{(partial_end - timedelta(seconds=1)).isoformat()}'",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, eof, assignment)
                assert_refused()

        # A daily-looking label with sub-day actual bounds cannot provide the
        # independent full-day proof (even though that subwindow reaches EOF).
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET window_start = %s, window_end = %s "
                "WHERE run_id = %s", (_at(day, 4), _at(day, 8), daily_runs[day]),
            )
            assert _forecast_target(connection, tenant_id, store_id) == (False, known_reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
@pytest.mark.parametrize("other_tenant", ("forecast", "unread-other"))
@pytest.mark.parametrize("tail", ("zero", "unrelated", "increase", "exit"))
def test_postgresql_forecast_unread_update_scope_requires_exact_settlement(
    intake_blank_db, day: date, other_tenant: str, tail: str,
) -> None:
    """Identical persisted U prefixes can precede either a D correction or an
    unrelated tail. No target lineage can establish which: both must refuse.
    Synthetic durable states only; execute the original installer and loader.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0), _at(FORECAST_TARGET_DAY + timedelta(days=1), 0), 10,
    )
    update_day = FORECAST_TARGET_DAY + timedelta(days=3)
    read_day = update_day + timedelta(days=1)
    start, partial_end = _at(read_day, 4), _at(read_day, 5)
    eof_start, eof_end = _at(read_day, 9), _at(read_day, 10)
    cursor_a, cursor_b = "000000000000000000000001", "000000000000000000000002"
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        _insert_transaction(
            connection, tenant_id=tenant_id, store_id=store_id, name="unread-second-order",
            event_time=_at(day, 11), amount=20, daily_runs=daily_runs,
        )
        _set_run(connection, daily_runs[day], "processed_count = 2, valid_loaded = 2")
        other_id, other_store, _ = _insert_store(
            connection, tenant=other_tenant, store="unread-prefix", opened_on=date(2024, 1, 1),
        )
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        assert installed["forecast"]["installer_sha256"] == hashlib.sha256(
            MODEL_READY_SQL_PATH.read_bytes()
        ).hexdigest()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        before = _forecast_rows(connection, tenant_id, store_id)
        partial = _insert_run(
            connection, name="unread-prefix", source_kind="orders",
            partition_key=update_day.isoformat(), started_at=start, finished_at=partial_end,
            processed_count=1, valid_loaded=1, final_cursor=cursor_a, partition_complete=False,
        )
        _insert_transaction(
            connection, tenant_id=other_id, store_id=other_store, name="unread-prefix-order",
            event_time=_at(update_day, 4), amount=11, daily_runs={update_day: partial},
        )

        def assert_refused(reason: str = "SOURCE_RUN_NOT_COMPLETE") -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        # No U lineage is present for either D or its required prior inputs.
        # The old value and clock are unchanged, but not known complete.
        assert connection.execute(
            "SELECT count(*) FROM data_plane.canonical_lineage "
            "WHERE run_id = %s AND tenant_id = %s AND canonical_id IN "
            "(SELECT transaction_id FROM core.transactions WHERE store_id = %s)",
            (partial, tenant_id, store_id),
        ).fetchone() == (0,)
        unknown = _forecast_rows(connection, tenant_id, store_id)[FORECAST_TARGET_DAY]
        for field in ("daily_net_revenue", "feature_snapshot_time", "source_snapshot_ids"):
            assert unknown[field] == before[FORECAST_TARGET_DAY][field]
        assert_refused()
        # Unknown scope must not hide an already known bad prior day.
        with connection.transaction(force_rollback=True):
            _set_run(connection, daily_runs[FORECAST_PRIOR_DAY], "reconciled = FALSE")
            assert_refused("PRIOR_SOURCE_NOT_COMPLETE")
        # Neither the event-day's old checkpoint EOF nor arbitrary source/day
        # completion can settle U. Wrong-cursor same-U EOF is refused too.
        unknown_scope = "SOURCE_RUN_NOT_COMPLETE"
        event_day_incomplete = unknown_scope if day == FORECAST_TARGET_DAY else "PRIOR_SOURCE_NOT_COMPLETE"
        for index, (kind, key, cursor, finished, reason) in enumerate((
            ("orders", day.isoformat(), f"forecast-cursor:{day}", eof_end, unknown_scope),
            ("orders", day.isoformat(), cursor_a, eof_end, event_day_incomplete),
            ("orders", read_day.isoformat(), None, eof_end + timedelta(days=1), unknown_scope),
            ("trade", update_day.isoformat(), cursor_a, eof_end, unknown_scope),
            ("orders", update_day.isoformat(), "wrong-cursor", eof_end, unknown_scope),
            ("orders", update_day.isoformat(), cursor_a, start - timedelta(seconds=1), unknown_scope),
        )):
            with connection.transaction(force_rollback=True):
                _insert_run(
                    connection, name=f"unread-unrelated-eof:{index}", source_kind=kind,
                    partition_key=key, resumed_from=cursor, final_cursor=cursor,
                    started_at=finished - timedelta(minutes=1), finished_at=finished,
                )
                assert_refused(reason)

        eof = _insert_run(
            connection, name="unread-real-eof", source_kind="orders",
            partition_key=update_day.isoformat(), resumed_from=cursor_a,
            final_cursor=cursor_a if tail == "zero" else cursor_b,
            started_at=eof_start, finished_at=eof_end,
            processed_count=0 if tail == "zero" else 1,
            valid_loaded=0 if tail == "zero" else 1,
        )
        delta = 0.0
        added_snapshots: set[str] = set()
        if tail == "unrelated":
            _insert_transaction(
                connection, tenant_id=other_id, store_id=other_store, name="unread-other-tail",
                event_time=_at(update_day, 9), amount=19, daily_runs={update_day: eof},
            )
        elif tail in ("increase", "exit"):
            txn_name = f"forecast:{day.isoformat()}"
            txn_id = _id(f"transaction:{txn_name}")
            old_amount = before[day]["daily_net_revenue"] - 20
            delta = 30 if tail == "increase" else -old_amount
            _insert_lineage(
                connection, name="unread-corrected-tail", run_id=eof, tenant_id=tenant_id,
                table="core.transactions", entity_id=txn_id, projected_at=eof_start,
            )
            snapshot = _id("snapshot:unread-corrected-tail")
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET source_id = %s "
                "WHERE source_snapshot_id = %s", (txn_name, snapshot),
            )
            connection.execute(
                "UPDATE data_plane.transaction_authority SET source_snapshot_id = %s "
                "WHERE transaction_id = %s", (snapshot, txn_id),
            )
            connection.execute(
                "UPDATE core.transactions SET net_amount = net_amount + %s, "
                "transaction_status = %s, observation_time = %s, ingested_at = %s "
                "WHERE transaction_id = %s",
                (delta, "refunded" if tail == "exit" else "succeeded", eof_start, eof_start, txn_id),
            )
            added_snapshots.add(str(snapshot))
        loaded = source.load(spec, bounds)
        expected_fingerprint = hashlib.sha256(
            (f"{spec.relation}|{','.join(spec.required_columns)}|"
             f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}").encode()
        ).hexdigest()
        assert loaded.query_sha256 == baseline.query_sha256 == expected_fingerprint
        assert loaded.relation == spec.relation
        assert loaded.bounds == bounds
        (row,) = loaded.rows
        assert row["tenant_id"] == tenant_id
        assert row["store_id"] == store_id
        assert row["view_version"] == spec.expected_view_version
        assert row["daily_net_revenue"] == pytest.approx(
            baseline.rows[0]["daily_net_revenue"] + (delta if day == FORECAST_TARGET_DAY else 0)
        )
        assert row["rolling_mean_28"] == pytest.approx(
            baseline.rows[0]["rolling_mean_28"] + (delta / 28 if day == FORECAST_PRIOR_DAY else 0)
        )
        assert set(row["source_snapshot_ids"]) == (
            set(baseline.rows[0]["source_snapshot_ids"]) | added_snapshots
        )
        changed = tail in ("increase", "exit")
        expected_clock = eof_end if changed else baseline.rows[0]["feature_snapshot_time"]
        assert row["feature_snapshot_time"] == expected_clock
        assert row["prediction_origin_time"] == expected_clock + timedelta(microseconds=1)
        assert row["label_maturity_time"] == (
            eof_end if changed and day == FORECAST_TARGET_DAY
            else baseline.rows[0]["label_maturity_time"]
        )
        # Real EOF availability, not a fabricated all-history maximum; an
        # unrelated fully accounted tail only removes its unknown-scope veto.
        assert _forecast_rows(connection, tenant_id, store_id)[day]["label_maturity_time"] == (
            eof_end if changed else before[day]["label_maturity_time"]
        )
        for assignment in (
            "source_database = 'unrelated_database'", "resumed_from = 'wrong-cursor'",
            "partition_complete = FALSE", "reconciled = FALSE", "status = 'FAILED'",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, eof, assignment)
                assert_refused(
                    "PRIOR_SOURCE_NOT_COMPLETE" if changed and day == FORECAST_PRIOR_DAY
                    else "SOURCE_RUN_NOT_COMPLETE"
                )
        for evidence in ("projection", "quarantine"):
            with connection.transaction(force_rollback=True):
                bad = _insert_run(
                    connection, name=f"unread-failed:{evidence}", source_kind="orders",
                    partition_key=update_day.isoformat(), status="FAILED", reconciled=False,
                    partition_complete=False, resumed_from=cursor_a,
                    started_at=partial_end + timedelta(minutes=1),
                    finished_at=partial_end + timedelta(minutes=2),
                )
                if evidence == "projection":
                    _insert_lineage(
                        connection, name="unread-failed-projection", run_id=bad,
                        tenant_id=other_id, table="core.stores", entity_id=other_store,
                        projected_at=partial_end + timedelta(minutes=2),
                    )
                else:
                    _insert_quarantine(
                        connection, name="unread-failed-quarantine", source_id="unread-order",
                        run_id=bad, partition_key=update_day.isoformat(),
                        quarantined_at=partial_end + timedelta(minutes=2),
                    )
                assert_refused(
                    "PRIOR_SOURCE_NOT_COMPLETE" if changed and day == FORECAST_PRIOR_DAY
                    else "SOURCE_RUN_NOT_COMPLETE"
                )


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
@pytest.mark.parametrize("update_partition", ("daily", "backfill"))
@pytest.mark.parametrize("suffix_change", ("unchanged", "increase", "exit"))
@pytest.mark.parametrize(
    ("corrected_status", "corrected_currency"),
    (("succeeded", "TWD"), ("refunded", "TWD"), ("failed", "TWD"),
     ("succeeded", "USD"), ("refunded", "USD"), ("failed", "USD")),
)
def test_postgresql_forecast_corrections_require_the_actual_source_partition_eof(
    intake_blank_db,
    day: date,
    update_partition: str,
    corrected_status: str,
    corrected_currency: str,
    suffix_change: str,
) -> None:
    """Synthetic durable writer states, not DataPlaneRunner execution: D loaded
    A and B to EOF; updatedAt U corrects both, but a bounded U read projects only
    A, including supported nonrevenue corrections. D resumes beyond both IDs to
    zero-row EOF. Only U's genuine continuation projecting B to EOF can admit
    the corrected TWD revenue, retaining A's lineage and U's completion clock.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0),
        _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
        10,
    )
    update_day = FORECAST_TARGET_DAY + timedelta(days=3)
    update_key = update_day.isoformat()
    window = BackfillWindow(_at(update_day, 0), _at(update_day + timedelta(days=1), 0), update_key)
    if update_partition == "backfill":
        (window,) = _windows(
            _at(update_day, 4), _at(update_day, 12), partition_days=1, max_partitions=1,
        )
        update_key = window.partition_key
    read_day = update_day + timedelta(days=1)
    start = _at(read_day, 4)
    partial_end = _at(read_day, 6)
    event_eof_end = _at(read_day, 8)
    eof_start = _at(read_day, 9)
    eof_end = _at(read_day, 10)
    cursor_a, cursor_b = "000000000000000000000001", "000000000000000000000002"
    reason = (
        "SOURCE_RUN_NOT_COMPLETE" if day == FORECAST_TARGET_DAY
        else "PRIOR_SOURCE_NOT_COMPLETE"
    )

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        a_name = f"forecast:{day.isoformat()}"
        a_id = _id(f"transaction:{a_name}")
        b_name = f"forecast-second:{day.isoformat()}"
        b_id = _insert_transaction(
            connection, tenant_id=tenant_id, store_id=store_id, name=b_name,
            event_time=_at(day, 11), amount=20.0, daily_runs=daily_runs,
        )
        connection.execute(
            "UPDATE data_plane.ingestion_runs SET processed_count = 2, valid_loaded = 2, "
            "final_cursor = %s WHERE run_id = %s", (cursor_b, daily_runs[day]),
        )
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == hashlib.sha256(
            MODEL_READY_SQL_PATH.read_bytes()
        ).hexdigest()
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        before = _forecast_rows(connection, tenant_id, store_id)

        def assert_refused() -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        def project_correction(
            name: str, txn_id: UUID, run_id: UUID, observed: datetime,
            *, status: str = "succeeded", currency: str = "TWD", amount_delta: int = 30,
        ) -> str:
            # A changed document yields a new content-addressed snapshot; keep
            # both the original source_id and old lineage, as the writer does.
            corrected_name = f"{name}:corrected"
            _insert_lineage(
                connection, name=corrected_name, run_id=run_id, tenant_id=tenant_id,
                table="core.transactions", entity_id=txn_id, projected_at=observed,
            )
            snapshot = _id(f"snapshot:{corrected_name}")
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET source_id = %s "
                "WHERE source_snapshot_id = %s", (name, snapshot),
            )
            connection.execute(
                "UPDATE data_plane.transaction_authority SET source_snapshot_id = %s "
                "WHERE transaction_id = %s", (snapshot, txn_id),
            )
            connection.execute(
                "UPDATE core.transactions SET "
                "net_amount = CASE WHEN %s = 'succeeded' THEN net_amount + %s ELSE 0 END, "
                "transaction_status = %s, currency = %s, "
                "observation_time = %s, ingested_at = %s WHERE transaction_id = %s",
                (status, amount_delta, status, currency, observed, observed, txn_id),
            )
            return str(snapshot)

        partial = _insert_run(
            connection, name=f"correction-partial:{day}", source_kind="orders",
            partition_key=update_key, window=window, started_at=start, finished_at=partial_end,
            final_cursor=cursor_a, processed_count=1, valid_loaded=1, partition_complete=False,
        )
        a_snapshot = project_correction(
            a_name, a_id, partial, start + timedelta(minutes=1),
            status=corrected_status, currency=corrected_currency,
        )
        a_before = before[day]["daily_net_revenue"] - 20
        a_after = a_before + 30 if (corrected_status, corrected_currency) == (
            "succeeded", "TWD"
        ) else 0
        revenue_delta = a_after - a_before
        assert_refused()
        # The event-day checkpoint C=B is unchanged, so _id>C excludes both
        # corrected orders even though createdAt is still D. The EOF is real
        # but belongs to D, not the incomplete updatedAt read U.
        _insert_run(
            connection, name=f"correction-event-day-empty-eof:{day}", source_kind="orders",
            partition_key=day.isoformat(), resumed_from=cursor_b, final_cursor=cursor_b,
            started_at=_at(read_day, 7), finished_at=event_eof_end,
        )
        assert connection.execute(
            "SELECT count(*) FROM data_plane.quarantined_records"
        ).fetchone() == (0,)
        assert _forecast_rows(connection, tenant_id, store_id)[day]["daily_net_revenue"] == (
            before[day]["daily_net_revenue"] + revenue_delta
        )
        assert_refused()

        eof = _insert_run(
            connection, name=f"correction-actual-eof:{day}", source_kind="orders",
            partition_key=update_key, window=window, resumed_from=cursor_a, final_cursor=cursor_b,
            started_at=eof_start, finished_at=eof_end, processed_count=1, valid_loaded=1,
        )
        b_status = "refunded" if suffix_change == "exit" else "succeeded"
        b_delta = 30 if suffix_change == "increase" else 0
        b_snapshot = project_correction(
            b_name, b_id, eof, eof_start + timedelta(minutes=1),
            status=b_status, amount_delta=b_delta,
        )
        b_after = 0 if suffix_change == "exit" else 20 + b_delta
        total_delta = revenue_delta + b_after - 20
        recovered = _forecast_rows(connection, tenant_id, store_id)
        if a_after + b_after == 0:
            # The original domain has no all-nonrevenue day. Do not invent a
            # zero target/feature: keep the real gap and refuse the loader.
            assert day not in recovered
            if day == FORECAST_PRIOR_DAY:
                assert _forecast_target(connection, tenant_id, store_id) == (
                    False, "INSUFFICIENT_28_DAY_HISTORY"
                )
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)
            return
        assert recovered[day]["label_maturity_time"] == eof_end
        loaded = source.load(spec, bounds)
        assert loaded.relation == baseline.relation == spec.relation
        assert loaded.bounds == baseline.bounds == bounds
        expected_fingerprint = hashlib.sha256(
            (
                f"{spec.relation}|{','.join(spec.required_columns)}|"
                f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}"
            ).encode()
        ).hexdigest()
        assert loaded.query_sha256 == baseline.query_sha256 == expected_fingerprint
        (row,) = loaded.rows
        assert row["view_version"] == spec.expected_view_version
        assert row["tenant_id"] == tenant_id
        assert row["store_id"] == store_id
        assert row["date"] == FORECAST_TARGET_DAY
        assert row["daily_net_revenue"] == pytest.approx(
            baseline.rows[0]["daily_net_revenue"]
            + (total_delta if day == FORECAST_TARGET_DAY else 0)
        )
        assert row["rolling_mean_28"] == pytest.approx(
            baseline.rows[0]["rolling_mean_28"]
            + (total_delta / 28 if day == FORECAST_PRIOR_DAY else 0)
        )
        assert row["feature_snapshot_time"] == eof_end > event_eof_end
        assert row["prediction_origin_time"] == eof_end + timedelta(microseconds=1)
        assert set(row["source_snapshot_ids"]) == (
            set(baseline.rows[0]["source_snapshot_ids"]) | {a_snapshot, b_snapshot}
        )
        assert row["label_maturity_time"] == (
            eof_end if day == FORECAST_TARGET_DAY else baseline.rows[0]["label_maturity_time"]
        )
        for earlier in (value for value in before if value < day):
            assert recovered[earlier] == before[earlier]

        # EOF of another source/key, an older EOF or bad reconciliation cannot
        # finish U; D's newer zero-row EOF still cannot substitute for it.
        for assignment in (
            "source_kind = 'trade'",
            f"partition_key = '{(update_day + timedelta(days=1)).isoformat()}'",
            f"finished_at = '{(partial_end - timedelta(seconds=1)).isoformat()}'",
            "partition_complete = FALSE",
            "reconciled = FALSE",
            "status = 'FAILED'",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, eof, assignment)
                assert_refused()


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
def test_postgresql_forecast_full_reread_recovers_only_preprojection_failure(
    intake_blank_db,
    day: date,
) -> None:
    """Synthetic durable states of run_partition: failure before apply_batch /
    checkpoint, then a new no-checkpoint read, either single-run or bounded and
    resumed to EOF. Exercise the installed SQL and original loader, not a
    second admission rule or a replay of failed snapshots.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0),
        _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
        10,
    )
    reason = (
        "SOURCE_RUN_NOT_COMPLETE" if day == FORECAST_TARGET_DAY
        else "PRIOR_SOURCE_NOT_COMPLETE"
    )
    failure_start = _at(day + timedelta(days=1), 1)
    failure_end = failure_start + timedelta(minutes=1)
    reread_start = _at(FORECAST_TARGET_DAY + timedelta(days=2), 4)
    reread_end = reread_start + timedelta(hours=1)

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == hashlib.sha256(
            MODEL_READY_SQL_PATH.read_bytes()
        ).hexdigest()
        source = PostgresModelReadySource(client)
        before = _forecast_rows(connection, tenant_id, store_id)
        baseline = source.load(spec, bounds)
        name = f"forecast:{day.isoformat()}"
        txn_id = _id(f"transaction:{name}")

        # The first attempt has no canonical projection, quarantine or cursor.
        # Remove the seed's successful day so Rgood really owns its first row;
        # no failed snapshot is replayed or fabricated as completion lineage.
        connection.execute(
            "DELETE FROM data_plane.canonical_lineage WHERE canonical_id = %s", (txn_id,)
        )
        connection.execute(
            "DELETE FROM data_plane.transaction_authority WHERE transaction_id = %s", (txn_id,)
        )
        connection.execute("DELETE FROM core.transactions WHERE transaction_id = %s", (txn_id,))
        connection.execute(
            "DELETE FROM data_plane.ingestion_runs WHERE run_id = %s", (daily_runs[day],)
        )
        failed_run = _insert_run(
            connection,
            name=f"forecast-before-projection-failure:{day}",
            source_kind="orders",
            partition_key=day.isoformat(),
            started_at=failure_start,
            finished_at=failure_end,
            status="FAILED",
            reconciled=False,
            partition_complete=False,
        )
        with pytest.raises(ModelReadyDataError, match="not trainable"):
            source.load(spec, bounds)

        reread_run = _insert_run(
            connection,
            name=f"forecast-full-reread:{day}",
            source_kind="orders",
            partition_key=day.isoformat(),
            started_at=reread_start,
            finished_at=reread_end,
            resumed_from=None,
            processed_count=1,
            valid_loaded=1,
        )
        _insert_transaction(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            name=name,
            event_time=_at(day, 10),
            amount=before[day]["daily_net_revenue"],
            daily_runs={day: reread_run},
        )
        # A later observation/projection is not backdated to the order's day.
        connection.execute(
            "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
            "WHERE transaction_id = %s",
            (reread_start, reread_start, txn_id),
        )
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
            (reread_start, txn_id),
        )
        recovered = _forecast_rows(connection, tenant_id, store_id)
        assert recovered[day]["label_maturity_time"] == reread_end
        target = recovered[FORECAST_TARGET_DAY]
        assert target["is_training_eligible"] is True
        assert target["exclusion_reason"] is None
        assert target["feature_snapshot_time"] == reread_end
        assert target["prediction_origin_time"] == reread_end + timedelta(microseconds=1)
        assert target["source_snapshot_ids"] == before[FORECAST_TARGET_DAY]["source_snapshot_ids"]
        if day == FORECAST_PRIOR_DAY:
            assert target["label_maturity_time"] == before[FORECAST_TARGET_DAY]["label_maturity_time"]
        for earlier_day in (date_ for date_ in before if date_ < day):
            assert recovered[earlier_day] == before[earlier_day]
        loaded = source.load(spec, bounds)
        assert loaded.bounds == bounds
        assert loaded.relation == spec.relation
        assert loaded.query_sha256 == baseline.query_sha256
        (row,) = loaded.rows
        assert row["view_version"] == spec.expected_view_version
        assert row["tenant_id"] == tenant_id
        assert row["store_id"] == store_id
        assert row["daily_net_revenue"] == baseline.rows[0]["daily_net_revenue"]
        assert row["rolling_mean_28"] == baseline.rows[0]["rolling_mean_28"]
        assert row["feature_snapshot_time"] == reread_end
        # Rbad is retained as FAILED, not rewritten into a successful run.
        assert connection.execute(
            "SELECT status FROM data_plane.ingestion_runs WHERE run_id = %s", (failed_run,)
        ).fetchone() == ("FAILED",)

        def assert_refused() -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        # Same successful EOF but resumed after a checkpoint (including zero
        # new rows) is not a full reread. Nor is a read overlapping the failure,
        # an inverted run interval, or an unrelated source/extraction window.
        for assignment in (
            "resumed_from = 'failed-chunk-last-order'",
            "resumed_from = 'failed-chunk-last-order', processed_count = 0, valid_loaded = 0",
            f"started_at = '{failure_end.isoformat()}'",
            f"started_at = '{failure_start.isoformat()}'",
            f"started_at = '{(reread_end + timedelta(seconds=1)).isoformat()}'",
            "source_kind = 'trade'",
            (f"partition_key = '{(day + timedelta(days=1)).isoformat()}', "
             f"window_start = '{_at(day + timedelta(days=1), 0).isoformat()}', "
             f"window_end = '{_at(day + timedelta(days=2), 0).isoformat()}'"),
            (f"partition_key = '{day.isoformat()}__{(day + timedelta(days=1)).isoformat()}', "
             f"window_start = '{_at(day, 12).isoformat()}'"),
            "partition_complete = FALSE",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, reread_run, assignment)
                assert_refused()

        # A bad attempt with durable quarantined records cannot be called a
        # preprojection transient failure just because fail_run left zeros.
        with connection.transaction(force_rollback=True):
            _insert_quarantine(
                connection,
                name=f"forecast-failed-reread-boundary:{day}",
                source_id=f"other-quarantined-order:{day}",
                run_id=failed_run,
                partition_key=day.isoformat(),
                quarantined_at=failure_end,
            )
            assert_refused()

        # Durable projection evidence likewise rules out the empty-failure
        # exception, even when the failed run's counters remain zero.
        with connection.transaction(force_rollback=True):
            _insert_lineage(
                connection,
                name=f"forecast-failed-projection:{day}",
                run_id=failed_run,
                tenant_id=tenant_id,
                table="core.stores",
                entity_id=store_id,
                projected_at=failure_end,
            )
            assert_refused()

        # A failure still open when the reread starts cannot be retired by it.
        for assignment in (
            f"finished_at = '{reread_start.isoformat()}'",
            "finished_at = NULL",
            "status = 'RUNNING'",
        ):
            with connection.transaction(force_rollback=True):
                _set_run(connection, failed_run, assignment)
                assert_refused()

        assert _forecast_target(connection, tenant_id, store_id) == (True, None)

        # The same from-beginning reread can exceed a per-run bound. R1 owns
        # this store's first order; R2 loads another store's order; R3 resumes
        # R2's durable final_cursor and reaches EOF with zero or one new order.
        # Neither partial chunk is a completion proof, even though both are
        # fully reconciled. No old FAILED row is rewritten or replayed.
        for eof_rows in (0, 1):
            with connection.transaction(force_rollback=True):
                _set_run(
                    connection, reread_run,
                    "partition_complete = FALSE, final_cursor = 'reread-cursor-1'",
                )
                assert_refused()
                other_tenant, other_store, _ = _insert_store(
                    connection, tenant="bounded-other", store="store",
                    opened_on=date(2024, 1, 1),
                )
                middle_start = reread_end + timedelta(minutes=1)
                middle_end = middle_start + timedelta(hours=1)
                middle_run = _insert_run(
                    connection,
                    name=f"forecast-bounded-middle:{day}:{eof_rows}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    resumed_from="reread-cursor-1",
                    final_cursor="reread-cursor-2",
                    started_at=middle_start,
                    finished_at=middle_end,
                    processed_count=1,
                    valid_loaded=1,
                    partition_complete=False,
                )
                _insert_transaction(
                    connection, tenant_id=other_tenant, store_id=other_store,
                    name=f"bounded-other:{day}:{eof_rows}",
                    event_time=_at(day, 11), amount=999.0,
                    daily_runs={day: middle_run},
                )
                assert_refused()
                eof_start = middle_end + timedelta(days=1)
                eof_end = eof_start + timedelta(hours=1)
                eof_run = _insert_run(
                    connection,
                    name=f"forecast-bounded-eof:{day}:{eof_rows}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    resumed_from="reread-cursor-2",
                    final_cursor="reread-cursor-3" if eof_rows else "reread-cursor-2",
                    started_at=eof_start,
                    finished_at=eof_end,
                    processed_count=eof_rows,
                    valid_loaded=eof_rows,
                )
                if eof_rows:
                    extra_name = f"bounded-eof-order:{day}"
                    _insert_transaction(
                        connection, tenant_id=tenant_id, store_id=store_id,
                        name=extra_name, event_time=_at(day, 12), amount=7.0,
                        daily_runs={day: eof_run},
                    )
                    extra_id = _id(f"transaction:{extra_name}")
                    connection.execute(
                        "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                        "WHERE transaction_id = %s", (eof_start, eof_start, extra_id),
                    )
                    connection.execute(
                        "UPDATE data_plane.canonical_lineage SET projected_at = %s "
                        "WHERE canonical_id = %s", (eof_start, extra_id),
                    )
                bounded = _forecast_rows(connection, tenant_id, store_id)
                assert bounded[day]["label_maturity_time"] == eof_end
                target = bounded[FORECAST_TARGET_DAY]
                assert target["is_training_eligible"] is True
                assert target["exclusion_reason"] is None
                assert target["feature_snapshot_time"] == eof_end
                assert target["prediction_origin_time"] == eof_end + timedelta(microseconds=1)
                if day == FORECAST_PRIOR_DAY:
                    assert target["label_maturity_time"] == before[FORECAST_TARGET_DAY][
                        "label_maturity_time"
                    ]
                for earlier_day in (date_ for date_ in before if date_ < day):
                    assert bounded[earlier_day] == before[earlier_day]
                bounded_loaded = source.load(spec, bounds)
                assert bounded_loaded.bounds == bounds
                assert bounded_loaded.relation == spec.relation
                assert bounded_loaded.query_sha256 == baseline.query_sha256
                (bounded_row,) = bounded_loaded.rows
                assert bounded_row["view_version"] == spec.expected_view_version
                assert bounded_row["tenant_id"] == tenant_id
                assert bounded_row["store_id"] == store_id
                assert bounded_row["feature_snapshot_time"] == eof_end
                assert bounded_row["daily_net_revenue"] == pytest.approx(
                    baseline.rows[0]["daily_net_revenue"]
                    + (7.0 * eof_rows if day == FORECAST_TARGET_DAY else 0.0)
                )
                assert bounded_row["rolling_mean_28"] == pytest.approx(
                    baseline.rows[0]["rolling_mean_28"]
                    + (7.0 * eof_rows / 28 if day == FORECAST_PRIOR_DAY else 0.0)
                )
                # EOF carries availability, not synthetic run IDs as snapshots.
                expected_snapshots = set(before[FORECAST_TARGET_DAY]["source_snapshot_ids"])
                if eof_rows:
                    expected_snapshots.add(str(_id(f"snapshot:{extra_name}")))
                assert set(bounded_row["source_snapshot_ids"]) == expected_snapshots
                assert connection.execute(
                    "SELECT status, partition_complete FROM data_plane.ingestion_runs "
                    "WHERE run_id = %s", (failed_run,),
                ).fetchone() == ("FAILED", False)

                # A clean EOF alone is insufficient. Break either cursor edge,
                # source/date scope, temporal ordering, or any run's integrity;
                # it must not accidentally join an unrelated from-beginning read.
                broken_chain = (
                    (reread_run, "resumed_from = 'unproven-checkpoint'"),
                    (reread_run, "final_cursor = 'wrong-root-cursor'"),
                    (reread_run, f"started_at = '{failure_end.isoformat()}'"),
                    (middle_run, "resumed_from = 'wrong-middle-cursor'"),
                    (middle_run, "final_cursor = NULL"),
                    (middle_run, "source_kind = 'trade'"),
                    (middle_run, f"partition_key = '{(day + timedelta(days=1)).isoformat()}'"),
                    (middle_run, f"started_at = '{reread_start.isoformat()}'"),
                    (middle_run, f"finished_at = '{(eof_start + timedelta(seconds=1)).isoformat()}'"),
                    (middle_run, "reconciled = FALSE"),
                    (middle_run, "processed_count = 2"),
                    (middle_run, "quarantined_count = 1"),
                    (middle_run, "status = 'FAILED', processed_count = 0, valid_loaded = 0"),
                    (eof_run, "resumed_from = 'wrong-eof-cursor'"),
                    (eof_run, "partition_complete = FALSE"),
                    (eof_run, f"finished_at = '{(middle_start - timedelta(seconds=1)).isoformat()}'"),
                )
                for run, assignment in broken_chain:
                    with connection.transaction(force_rollback=True):
                        _set_run(connection, run, assignment)
                        assert_refused()
                with connection.transaction(force_rollback=True):
                    _insert_quarantine(
                        connection, name=f"bounded-failed-quarantine:{day}:{eof_rows}",
                        source_id="unresolved-failed-order", run_id=failed_run,
                        partition_key=day.isoformat(), quarantined_at=failure_end,
                    )
                    assert_refused()
                assert _forecast_target(connection, tenant_id, store_id) == (True, None)


@pytest.mark.parametrize("day", (FORECAST_TARGET_DAY, FORECAST_PRIOR_DAY))
@pytest.mark.parametrize("partial_chunks", (1, 3))
@pytest.mark.parametrize("eof_rows", (0, 1))
def test_postgresql_forecast_empty_failures_at_every_resume_boundary(
    intake_blank_db,
    day: date,
    partial_chunks: int,
    eof_rows: int,
) -> None:
    """All subsets of failures before R1, between each clean bounded chunk and
    EOF, and after EOF. Two empty attempts at each selected boundary retain the
    original cursor; only a later matching clean suffix to EOF recovers them.
    These are synthetic writer states, not a DataPlaneRunner execution.
    """
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0),
        _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
        10,
    )
    reason = (
        "SOURCE_RUN_NOT_COMPLETE" if day == FORECAST_TARGET_DAY
        else "PRIOR_SOURCE_NOT_COMPLETE"
    )
    start = _at(FORECAST_TARGET_DAY + timedelta(days=3), 4)

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == hashlib.sha256(
            MODEL_READY_SQL_PATH.read_bytes()
        ).hexdigest()
        source = PostgresModelReadySource(client)
        baseline = source.load(spec, bounds)
        before = _forecast_rows(connection, tenant_id, store_id)
        expected_fingerprint = hashlib.sha256(
            (
                f"{spec.relation}|{','.join(spec.required_columns)}|"
                f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}"
            ).encode()
        ).hexdigest()
        other_tenant, other_store, _ = _insert_store(
            connection, tenant="boundary-other", store="store", opened_on=date(2024, 1, 1),
        )
        # R1 owns this store's row; intermediate chunks own another tenant's
        # rows. The final EOF may load one more real order or zero new rows.
        root = daily_runs[day]
        connection.execute(
            "UPDATE data_plane.ingestion_runs SET partition_complete = FALSE, "
            "started_at = %s, finished_at = %s, final_cursor = 'boundary-1' WHERE run_id = %s",
            (start, start + timedelta(hours=1), root),
        )
        txn_id = _id(f"transaction:forecast:{day.isoformat()}")
        connection.execute(
            "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
            "WHERE transaction_id = %s", (start, start, txn_id),
        )
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE canonical_id = %s",
            (start, txn_id),
        )
        segments = [root]
        for index in range(1, partial_chunks + 1):
            is_eof = index == partial_chunks
            segment_start = start + timedelta(hours=3 * index)
            count = eof_rows if is_eof else 1
            run = _insert_run(
                connection, name=f"boundary-segment:{day}:{index}",
                source_kind="orders", partition_key=day.isoformat(),
                resumed_from=f"boundary-{index}",
                final_cursor=f"boundary-{index + 1}" if count else f"boundary-{index}",
                started_at=segment_start, finished_at=segment_start + timedelta(hours=1),
                processed_count=count, valid_loaded=count, partition_complete=is_eof,
            )
            segments.append(run)
            if count:
                name = f"boundary-order:{day}:{index}"
                new_txn = _insert_transaction(
                    connection,
                    tenant_id=tenant_id if is_eof else other_tenant,
                    store_id=store_id if is_eof else other_store,
                    name=name, event_time=_at(day, 11), amount=7.0,
                    daily_runs={day: run},
                )
                connection.execute(
                    "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                    "WHERE transaction_id = %s", (segment_start, segment_start, new_txn),
                )
                connection.execute(
                    "UPDATE data_plane.canonical_lineage SET projected_at = %s "
                    "WHERE canonical_id = %s", (segment_start, new_txn),
                )
        eof_end = start + timedelta(hours=3 * partial_chunks + 1)
        tail_start = start + timedelta(hours=3 * (partial_chunks + 1))
        final_cursor = f"boundary-{partial_chunks + eof_rows}"
        snapshots = set(before[FORECAST_TARGET_DAY]["source_snapshot_ids"])
        if eof_rows:
            snapshots.add(str(_id(f"snapshot:boundary-order:{day}:{partial_chunks}")))

        def assert_refused() -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        def assert_admitted(expected_eof: datetime) -> None:
            rows = _forecast_rows(connection, tenant_id, store_id)
            assert rows[day]["label_maturity_time"] == expected_eof
            assert rows[FORECAST_TARGET_DAY]["exclusion_reason"] is None
            loaded = source.load(spec, bounds)
            assert loaded.relation == spec.relation
            assert loaded.bounds == bounds
            assert loaded.query_sha256 == baseline.query_sha256 == expected_fingerprint
            (row,) = loaded.rows
            assert row["view_version"] == spec.expected_view_version
            assert row["tenant_id"] == tenant_id
            assert row["store_id"] == store_id
            assert row["date"] == FORECAST_TARGET_DAY
            assert row["feature_snapshot_time"] == expected_eof
            assert row["prediction_origin_time"] == expected_eof + timedelta(microseconds=1)
            assert row["daily_net_revenue"] == pytest.approx(
                baseline.rows[0]["daily_net_revenue"]
                + (7.0 * eof_rows if day == FORECAST_TARGET_DAY else 0.0)
            )
            assert row["rolling_mean_28"] == pytest.approx(
                baseline.rows[0]["rolling_mean_28"]
                + (7.0 * eof_rows / 28 if day == FORECAST_PRIOR_DAY else 0.0)
            )
            assert set(row["source_snapshot_ids"]) == snapshots
            if day == FORECAST_PRIOR_DAY:
                assert row["label_maturity_time"] == baseline.rows[0]["label_maturity_time"]
            for earlier_day in (value for value in before if value < day):
                assert rows[earlier_day] == before[earlier_day]

        assert_admitted(eof_end)
        # Bitmask enumerates every nonempty combination of boundary positions,
        # not merely a single failure placed before the from-beginning root.
        for mask in range(1, 1 << (partial_chunks + 2)):
            with connection.transaction(force_rollback=True):
                failures = []
                for slot in range(partial_chunks + 2):
                    if not mask & (1 << slot):
                        continue
                    successor_start = start + timedelta(hours=3 * slot)
                    cursor = None if slot == 0 else (
                        final_cursor if slot == partial_chunks + 1 else f"boundary-{slot}"
                    )
                    for attempt in range(2):
                        failure_start = successor_start - timedelta(minutes=50 - 20 * attempt)
                        failure_end = failure_start + timedelta(minutes=10)
                        run = _insert_run(
                            connection, name=f"boundary-empty:{mask}:{slot}:{attempt}",
                            source_kind="orders", partition_key=day.isoformat(),
                            status="FAILED", reconciled=False, partition_complete=False,
                            resumed_from=cursor, started_at=failure_start, finished_at=failure_end,
                        )
                        failures.append((slot, run, successor_start, failure_end))
                has_tail_failure = bool(mask & (1 << (partial_chunks + 1)))
                expected_eof = eof_end
                if has_tail_failure:
                    # Keeping the original successful EOF must not mask even
                    # an empty later failed attempt. Only a later retry counts.
                    assert_refused()
                    expected_eof = tail_start + timedelta(hours=1)
                    _insert_run(
                        connection, name=f"boundary-tail-eof:{mask}",
                        source_kind="orders", partition_key=day.isoformat(),
                        resumed_from=final_cursor, final_cursor=final_cursor,
                        started_at=tail_start, finished_at=expected_eof,
                    )
                assert_admitted(expected_eof)

                # For singleton slots exercise every trust boundary as well as
                # the all-positions positives above. Empty default counters
                # cannot hide projection/quarantine or an advanced checkpoint.
                if mask.bit_count() == 1:
                    slot, failed, successor_start, failure_end = failures[-1]
                    assignments = [
                        "status = 'RUNNING', finished_at = NULL",
                        "finished_at = NULL",
                        "processed_count = 1",
                        "valid_loaded = 1",
                        "quarantined_count = 1",
                        f"finished_at = '{successor_start.isoformat()}'",
                    ]
                    if slot:
                        assignments.append("resumed_from = 'skipped-failed-boundary'")
                    for assignment in assignments:
                        with connection.transaction(force_rollback=True):
                            _set_run(connection, failed, assignment)
                            assert_refused()
                    with connection.transaction(force_rollback=True):
                        _insert_quarantine(
                            connection, name=f"boundary-quarantine:{slot}",
                            source_id="unread-order", run_id=failed,
                            partition_key=day.isoformat(), quarantined_at=failure_end,
                        )
                        assert_refused()
                    with connection.transaction(force_rollback=True):
                        _insert_lineage(
                            connection, name=f"boundary-projection:{slot}", run_id=failed,
                            tenant_id=tenant_id, table="core.stores", entity_id=store_id,
                            projected_at=failure_end,
                        )
                        assert_refused()
                    # Break the suffix linking this retry to EOF. An unrelated
                    # cursor/day/source or overlapping interval cannot retire it.
                    successor = segments[slot] if slot <= partial_chunks else _id(
                        f"run:boundary-tail-eof:{mask}"
                    )
                    for assignment in (
                        "resumed_from = 'advanced-checkpoint'",
                        "source_kind = 'trade'",
                        f"partition_key = '{(day + timedelta(days=1)).isoformat()}'",
                        f"started_at = '{failure_end.isoformat()}'",
                        "partition_complete = FALSE" if slot >= partial_chunks
                        else "final_cursor = 'broken-cursor-edge'",
                    ):
                        with connection.transaction(force_rollback=True):
                            _set_run(connection, successor, assignment)
                            assert_refused()
                assert connection.execute(
                    "SELECT count(*) FROM data_plane.ingestion_runs "
                    "WHERE status = 'FAILED' AND partition_key = %s", (day.isoformat(),),
                ).fetchone() == (len(failures),)
                assert_admitted(expected_eof)


def _insert_quarantine(
    connection,
    *,
    name: str,
    source_id: str,
    run_id: UUID,
    partition_key: str,
    quarantined_at: datetime,
    source_kind: str = "orders",
    resolved_at: datetime | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO data_plane.quarantined_records (
            source_snapshot_id, source_kind, source_id, run_id,
            partition_key, quarantined_at, resolved_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            _id(f"quarantine-snapshot:{name}"),
            source_kind,
            source_id,
            run_id,
            partition_key,
            quarantined_at,
            resolved_at,
        ),
    )


def test_postgresql_forecast_view_refuses_unresolved_later_update_quarantine(
    intake_blank_db,
) -> None:
    """The orders source also windows on updatedAt, so a later update of an
    already projected order is read -- and may be quarantined -- by another
    day's partition. That partition's FAILED chunk keeps its schema-default zero
    counters and adds no lineage, so neither the order day's EOF proof nor the
    lineage run predicate sees the dropped update; the retained quarantine
    evidence must keep the stale day out of the target and its 28 prior days."""
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(
        _at(FORECAST_FIRST_DAY, 0),
        _at(FORECAST_TARGET_DAY + timedelta(days=1), 0),
        10,
    )
    expected_query_sha256 = hashlib.sha256(
        (
            f"{spec.relation}|{','.join(spec.required_columns)}|"
            f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}"
        ).encode()
    ).hexdigest()
    update_day = FORECAST_TARGET_DAY + timedelta(days=3)
    read_day = update_day + timedelta(days=1)

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_id, store_id, daily_runs = _seed_forecast_history(connection)
        client = _PsycopgInstallationClient(connection)
        installed = ModelReadyViewInstaller(client).install()
        digest = hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest()
        assert installed["forecast"]["view_version"] == spec.expected_view_version
        assert installed["forecast"]["installer_sha256"] == digest
        source = PostgresModelReadySource(client)
        baseline = _forecast_rows(connection, tenant_id, store_id)
        (baseline_row,) = source.load(spec, bounds).rows

        def assert_target_refused(reason: str) -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (False, reason)
            with pytest.raises(ModelReadyDataError, match="not trainable"):
                source.load(spec, bounds)

        def assert_target_admitted() -> None:
            assert _forecast_target(connection, tenant_id, store_id) == (True, None)
            loaded = source.load(spec, bounds)
            assert loaded.query_sha256 == expected_query_sha256
            assert loaded.bounds == bounds
            (row,) = loaded.rows
            assert row["view_version"] == spec.expected_view_version
            assert row["tenant_id"] == tenant_id
            assert row["store_id"] == store_id
            assert row["date"] == FORECAST_TARGET_DAY
            assert row["label_maturity_time"] == baseline_row["label_maturity_time"]
            assert row["feature_snapshot_time"] == baseline_row["feature_snapshot_time"]

        for day, reason in (
            (FORECAST_TARGET_DAY, "SOURCE_RUN_NOT_COMPLETE"),
            (FORECAST_PRIOR_DAY, "PRIOR_SOURCE_NOT_COMPLETE"),
        ):
            order_id = f"forecast:{day.isoformat()}"
            projected_at = _at(day, 13)

            # The updatedAt-day partition failed on the order's later update
            # after quarantining it; its counters keep their zero defaults.
            # Even a zero-row EOF of that partition does not clear the stale
            # row, nor does the order day's own EOF proof.
            with connection.transaction(force_rollback=True):
                failed_update_run = _insert_run(
                    connection,
                    name=f"forecast-later-update-failed:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=update_day.isoformat(),
                    finished_at=None,
                    status="FAILED",
                )
                _insert_quarantine(
                    connection,
                    name=f"later-update:{day.isoformat()}",
                    source_id=order_id,
                    run_id=failed_update_run,
                    partition_key=update_day.isoformat(),
                    quarantined_at=_at(read_day, 4),
                )
                _insert_run(
                    connection,
                    name=f"forecast-later-update-eof:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=update_day.isoformat(),
                    finished_at=_at(read_day, 6),
                )
                assert_target_refused(reason)

                # Resolution removes this known-order quarantine veto, but
                # does not settle a FAILED extraction with unknown unread tail.
                # An arbitrary later EOF cannot erase quarantined failed work.
                connection.execute(
                    """
                    UPDATE data_plane.quarantined_records
                    SET resolved_at = %s
                    WHERE source_snapshot_id = %s
                    """,
                    (
                        _at(read_day, 8),
                        _id(f"quarantine-snapshot:later-update:{day.isoformat()}"),
                    ),
                )
                assert_target_refused("SOURCE_RUN_NOT_COMPLETE")

            # The same failed chunk inside the order day's own partition, after
            # a later zero-row EOF of that partition, is refused as well.
            with connection.transaction(force_rollback=True):
                failed_same_day_run = _insert_run(
                    connection,
                    name=f"forecast-same-day-failed:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=None,
                    status="FAILED",
                )
                _insert_quarantine(
                    connection,
                    name=f"same-day:{day.isoformat()}",
                    source_id=order_id,
                    run_id=failed_same_day_run,
                    partition_key=day.isoformat(),
                    quarantined_at=_at(day + timedelta(days=1), 2),
                )
                _insert_run(
                    connection,
                    name=f"forecast-same-day-eof:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=day.isoformat(),
                    finished_at=_at(day + timedelta(days=1), 4),
                )
                assert_target_refused(reason)

            # Superseded/order-unrelated quarantine evidence alone does not
            # make this projected order stale. It cannot, however, settle an
            # incomplete orders run whose unobserved tail remains unknown.
            unrelated_partition = (FORECAST_FIRST_DAY - timedelta(days=10)).isoformat()
            with connection.transaction(force_rollback=True):
                earlier_run = _insert_run(
                    connection,
                    name=f"forecast-earlier-version:{day.isoformat()}",
                    source_kind="orders",
                    partition_key=unrelated_partition,
                    finished_at=_at(day, 2),
                    processed_count=1,
                    quarantined_count=1,
                    reconciled=False,
                    status="RECONCILIATION_FAILED",
                )
                _insert_quarantine(
                    connection,
                    name=f"earlier-version:{day.isoformat()}",
                    source_id=order_id,
                    run_id=earlier_run,
                    partition_key=unrelated_partition,
                    quarantined_at=projected_at - timedelta(hours=11),
                )
                _insert_quarantine(
                    connection,
                    name=f"unrelated-order:{day.isoformat()}",
                    source_id=f"forecast-unrelated:{day.isoformat()}",
                    run_id=earlier_run,
                    partition_key=update_day.isoformat(),
                    quarantined_at=_at(update_day, 4),
                )
                _insert_quarantine(
                    connection,
                    name=f"other-source:{day.isoformat()}",
                    source_id=order_id,
                    source_kind="trade",
                    run_id=earlier_run,
                    partition_key=update_day.isoformat(),
                    quarantined_at=_at(update_day, 4),
                )
                assert_target_refused("SOURCE_RUN_NOT_COMPLETE")

            # Preserve the positive quarantine-resolution rule when its run
            # really is fully accounted for: no unresolved extraction is hidden
            # behind the absence of this order's lineage.
            with connection.transaction(force_rollback=True):
                completed = _insert_run(
                    connection, name=f"forecast-accounted-update:{day}", source_kind="orders",
                    partition_key=update_day.isoformat(), finished_at=_at(read_day, 6),
                )
                _insert_quarantine(
                    connection, name=f"accounted-quarantine:{day}", source_id=order_id,
                    run_id=completed, partition_key=update_day.isoformat(),
                    quarantined_at=_at(read_day, 4),
                )
                assert_target_refused(reason)
                connection.execute(
                    "UPDATE data_plane.quarantined_records SET resolved_at = %s "
                    "WHERE run_id = %s", (_at(read_day, 8), completed),
                )
                assert_target_admitted()

        assert _forecast_rows(connection, tenant_id, store_id) == baseline


def test_postgresql_install_validation_failure_rolls_back_ddl_and_registry(
    intake_blank_db,
    tmp_path: Path,
) -> None:
    registry_entry = (
        "        'model_ready.heatzone_training_view',\n"
        "        'heatzone_training_view',\n"
        "        'heatzone-training-view-v2',"
    )
    assert MODEL_READY_SQL.count(registry_entry) == 1
    invalid_sql = (
        "CREATE TABLE public.model_ready_atomic_probe (value INTEGER NOT NULL);\n"
        "INSERT INTO public.model_ready_atomic_probe VALUES (1);\n"
        + MODEL_READY_SQL.replace(
            registry_entry,
            registry_entry.replace(
                "'heatzone-training-view-v2'",
                "'heatzone-training-view-invalid'",
            ),
        )
    )
    sql_path = tmp_path / "invalid_model_ready_views.sql"
    sql_path.write_text(invalid_sql, encoding="utf-8")

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        installer = ModelReadyViewInstaller(
            _PsycopgInstallationClient(connection),
            sql_path=sql_path,
        )

        with pytest.raises(ModelReadyViewInstallError, match="version mismatch"):
            installer.install()

        assert connection.execute(
            "SELECT to_regclass('public.model_ready_atomic_probe')"
        ).fetchone() == (None,)
        assert connection.execute(
            "SELECT to_regclass('model_ready.view_contracts')"
        ).fetchone() == (None,)


def test_model_ready_views_propagate_null_measurements_and_avoid_fake_defaults(
    intake_blank_db,
) -> None:
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        tenant_a, target_a, tenant_c, target_c, daily_runs = _seed_point_in_time_history(connection)
        connection.execute(MODEL_READY_SQL)

        # 1. Reverse test: When geocode_confidence is NULL, candidate_site_view confidence must be NULL (not 1.0 or 0.0)
        connection.execute(
            """
            UPDATE data_plane.place_geography
            SET geocode_confidence = NULL
            WHERE store_id = %s
            """,
            (target_a,),
        )
        site_null_row = connection.execute(
            """
            SELECT confidence
            FROM model_ready.candidate_site_view
            WHERE tenant_id = %s AND store_id = %s
            """,
            (tenant_a, target_a),
        ).fetchone()
        assert site_null_row is not None
        assert site_null_row[0] is None, (
            f"Expected NULL confidence for missing geocode, got {site_null_row[0]}"
        )

        # 2. Positive test: When geocode_confidence is explicitly measured (e.g. 0.65), confidence must reflect 0.65
        connection.execute(
            """
            UPDATE data_plane.place_geography
            SET geocode_confidence = 0.65
            WHERE store_id = %s
            """,
            (target_a,),
        )
        site_measured_row = connection.execute(
            """
            SELECT confidence
            FROM model_ready.candidate_site_view
            WHERE tenant_id = %s AND store_id = %s
            """,
            (tenant_a, target_a),
        ).fetchone()
        assert site_measured_row is not None
        assert site_measured_row[0] == pytest.approx(0.65)

        # 3. HeatZone: When average geocode confidence is NULL, confidence must be NULL
        connection.execute(
            """
            UPDATE data_plane.place_geography
            SET geocode_confidence = NULL
            WHERE tenant_id = %s AND h3_res_9 = %s
            """,
            (tenant_a, H3_INDEX),
        )
        zone_null_row = connection.execute(
            """
            SELECT confidence
            FROM model_ready.heatzone_training_view
            WHERE tenant_id = %s AND h3_index = %s AND origin_date = %s
            """,
            (tenant_a, H3_INDEX, ORIGIN),
        ).fetchone()
        assert zone_null_row is not None
        assert zone_null_row[0] is None, (
            f"Expected NULL confidence for heatzone when unmeasured, got {zone_null_row[0]}"
        )

def _compile_dbt_sql(sql_path: Path) -> str:
    raw = sql_path.read_text(encoding="utf-8")
    compiled = re.sub(r"\{\{\s*var\([^)]+\)\s*\}\}", "CURRENT_TIMESTAMP", raw)
    return compiled


def test_dbt_candidate_site_view_runtime_null_propagation_and_single_sided_absence(
    intake_blank_db,
) -> None:
    dbt_dir = Path(__file__).parents[2] / "pipelines/dbt/models/model_ready"
    candidate_sql = _compile_dbt_sql(dbt_dir / "candidate_site_view.sql")

    with intake_blank_db.connect() as connection:
        connection.execute(
            """
            CREATE SCHEMA IF NOT EXISTS expansion;
            CREATE SCHEMA IF NOT EXISTS core;

            CREATE TABLE IF NOT EXISTS core.address_locations (
                address_id UUID PRIMARY KEY,
                city TEXT,
                district TEXT,
                latitude NUMERIC,
                longitude NUMERIC,
                geocode_confidence NUMERIC,
                h3_res_9 TEXT
            );

            CREATE TABLE IF NOT EXISTS expansion.listings (
                listing_id UUID PRIMARY KEY,
                address_id UUID,
                rent_amount NUMERIC,
                area_ping NUMERIC,
                frontage_m NUMERIC,
                floor NUMERIC,
                utility_electricity_flag BOOLEAN,
                utility_drainage_flag BOOLEAN,
                utility_gas_flag BOOLEAN,
                confidence NUMERIC,
                listing_status TEXT
            );

            CREATE TABLE IF NOT EXISTS expansion.candidate_sites (
                candidate_site_id UUID PRIMARY KEY,
                listing_id UUID,
                address_id UUID,
                target_format_code TEXT,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        connection.execute(f"CREATE OR REPLACE VIEW expansion.candidate_site_view AS {candidate_sql};")

        # 1. Both measurements present: listing=0.85, geocode=0.65 -> confidence=0.65
        site_1 = _id("site:both_present")
        list_1 = _id("listing:both_present")
        addr_1 = _id("addr:both_present")
        connection.execute(
            "INSERT INTO core.address_locations (address_id, geocode_confidence, h3_res_9) VALUES (%s, 0.65, %s)",
            (addr_1, H3_INDEX),
        )
        connection.execute(
            "INSERT INTO expansion.listings (listing_id, address_id, rent_amount, area_ping, confidence, listing_status) VALUES (%s, %s, 50000, 30, 0.85, 'active')",
            (list_1, addr_1),
        )
        connection.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id, listing_id, address_id, target_format_code) VALUES (%s, %s, %s, 'ODAY_G2')",
            (site_1, list_1, addr_1),
        )

        row_1 = connection.execute(
            "SELECT confidence, data_quality_score, is_training_eligible FROM expansion.candidate_site_view WHERE candidate_site_id = %s",
            (site_1,),
        ).fetchone()
        assert row_1 is not None
        assert float(row_1[0]) == pytest.approx(0.65)
        assert float(row_1[1]) == pytest.approx(1.0)
        assert row_1[2] is True

        # 2. Single-sided NULL (listing confidence NULL): listing=NULL, geocode=0.65 -> confidence=NULL
        site_2 = _id("site:listing_null")
        list_2 = _id("listing:null_confidence")
        addr_2 = _id("addr:listing_null")
        connection.execute(
            "INSERT INTO core.address_locations (address_id, geocode_confidence, h3_res_9) VALUES (%s, 0.65, %s)",
            (addr_2, H3_INDEX),
        )
        connection.execute(
            "INSERT INTO expansion.listings (listing_id, address_id, rent_amount, area_ping, confidence, listing_status) VALUES (%s, %s, 50000, 30, NULL, 'active')",
            (list_2, addr_2),
        )
        connection.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id, listing_id, address_id, target_format_code) VALUES (%s, %s, %s, 'ODAY_G2')",
            (site_2, list_2, addr_2),
        )

        row_2 = connection.execute(
            "SELECT confidence FROM expansion.candidate_site_view WHERE candidate_site_id = %s",
            (site_2,),
        ).fetchone()
        assert row_2 is not None
        assert row_2[0] is None, f"Expected NULL confidence when listing confidence is NULL, got {row_2[0]}"

        # 3. Single-sided NULL (geocode confidence NULL): listing=0.85, geocode=NULL -> confidence=NULL
        site_3 = _id("site:geocode_null")
        list_3 = _id("listing:geocode_null")
        addr_3 = _id("addr:null_geocode")
        connection.execute(
            "INSERT INTO core.address_locations (address_id, geocode_confidence, h3_res_9) VALUES (%s, NULL, %s)",
            (addr_3, H3_INDEX),
        )
        connection.execute(
            "INSERT INTO expansion.listings (listing_id, address_id, rent_amount, area_ping, confidence, listing_status) VALUES (%s, %s, 50000, 30, 0.85, 'active')",
            (list_3, addr_3),
        )
        connection.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id, listing_id, address_id, target_format_code) VALUES (%s, %s, %s, 'ODAY_G2')",
            (site_3, list_3, addr_3),
        )

        row_3 = connection.execute(
            "SELECT confidence FROM expansion.candidate_site_view WHERE candidate_site_id = %s",
            (site_3,),
        ).fetchone()
        assert row_3 is not None
        assert row_3[0] is None, f"Expected NULL confidence when geocode confidence is NULL, got {row_3[0]}"

        # 4. Both NULL: listing=NULL, geocode=NULL -> confidence=NULL
        site_4 = _id("site:both_null")
        list_4 = _id("listing:both_null")
        addr_4 = _id("addr:both_null")
        connection.execute(
            "INSERT INTO core.address_locations (address_id, geocode_confidence, h3_res_9) VALUES (%s, NULL, %s)",
            (addr_4, H3_INDEX),
        )
        connection.execute(
            "INSERT INTO expansion.listings (listing_id, address_id, rent_amount, area_ping, confidence, listing_status) VALUES (%s, %s, 50000, 30, NULL, 'active')",
            (list_4, addr_4),
        )
        connection.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id, listing_id, address_id, target_format_code) VALUES (%s, %s, %s, 'ODAY_G2')",
            (site_4, list_4, addr_4),
        )

        row_4 = connection.execute(
            "SELECT confidence FROM expansion.candidate_site_view WHERE candidate_site_id = %s",
            (site_4,),
        ).fetchone()
        assert row_4 is not None
        assert row_4[0] is None, f"Expected NULL confidence when both are NULL, got {row_4[0]}"

        # 5. Missing / zero rent exclusion check
        site_5 = _id("site:zero_rent")
        list_5 = _id("listing:zero_rent")
        addr_5 = _id("addr:zero_rent")
        connection.execute(
            "INSERT INTO core.address_locations (address_id, geocode_confidence, h3_res_9) VALUES (%s, 0.70, %s)",
            (addr_5, H3_INDEX),
        )
        connection.execute(
            "INSERT INTO expansion.listings (listing_id, address_id, rent_amount, area_ping, confidence, listing_status) VALUES (%s, %s, 0, 30, 0.80, 'active')",
            (list_5, addr_5),
        )
        connection.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id, listing_id, address_id, target_format_code) VALUES (%s, %s, %s, 'ODAY_G2')",
            (site_5, list_5, addr_5),
        )

        row_5 = connection.execute(
            "SELECT is_training_eligible, exclusion_reason, data_quality_score FROM expansion.candidate_site_view WHERE candidate_site_id = %s",
            (site_5,),
        ).fetchone()
        assert row_5 is not None
        assert row_5[0] is False
        assert row_5[1] == "missing_rent"
        assert float(row_5[2]) == pytest.approx(0.0)


def test_dbt_geo_grid_view_runtime_null_propagation_and_single_sided_absence(
    intake_blank_db,
) -> None:
    dbt_dir = Path(__file__).parents[2] / "pipelines/dbt/models/model_ready"
    geo_sql = _compile_dbt_sql(dbt_dir / "geo_grid_view.sql")

    with intake_blank_db.connect() as connection:
        connection.execute(
            """
            CREATE SCHEMA IF NOT EXISTS geo;
            CREATE SCHEMA IF NOT EXISTS expansion;
            CREATE SCHEMA IF NOT EXISTS core;

            CREATE TABLE IF NOT EXISTS geo.h3_cells (
                geo_cell_id UUID PRIMARY KEY,
                h3_index TEXT NOT NULL UNIQUE,
                h3_resolution INTEGER NOT NULL,
                admin_city TEXT,
                admin_district TEXT
            );

            CREATE TABLE IF NOT EXISTS geo.pois (
                poi_id UUID PRIMARY KEY,
                geo_cell_id UUID REFERENCES geo.h3_cells(geo_cell_id),
                poi_category TEXT NOT NULL,
                confidence NUMERIC
            );

            CREATE TABLE IF NOT EXISTS geo.competitor_stores (
                competitor_id UUID PRIMARY KEY,
                geo_cell_id UUID REFERENCES geo.h3_cells(geo_cell_id),
                status TEXT NOT NULL,
                estimated_capacity NUMERIC,
                confidence NUMERIC
            );

            CREATE TABLE IF NOT EXISTS core.address_locations (
                address_id UUID PRIMARY KEY,
                h3_res_9 TEXT
            );

            CREATE TABLE IF NOT EXISTS expansion.listings (
                listing_id UUID PRIMARY KEY,
                address_id UUID,
                rent_amount NUMERIC,
                area_ping NUMERIC,
                listing_status TEXT
            );
            """
        )
        connection.execute(f"CREATE OR REPLACE VIEW geo.geo_grid_view AS {geo_sql};")

        cell_1_id = _id("cell:both_present")
        cell_1_h3 = "89263064c2ff001"
        connection.execute(
            "INSERT INTO geo.h3_cells (geo_cell_id, h3_index, h3_resolution, admin_city, admin_district) VALUES (%s, %s, 9, 'Taipei', 'Zhongzheng')",
            (cell_1_id, cell_1_h3),
        )
        # POI with confidence 0.90
        connection.execute(
            "INSERT INTO geo.pois (poi_id, geo_cell_id, poi_category, confidence) VALUES (%s, %s, 'school', 0.90)",
            (_id("poi:1"), cell_1_id),
        )
        # Competitor with confidence 0.75
        connection.execute(
            "INSERT INTO geo.competitor_stores (competitor_id, geo_cell_id, status, estimated_capacity, confidence) VALUES (%s, %s, 'active', 100, 0.75)",
            (_id("comp:1"), cell_1_id),
        )

        row_1 = connection.execute(
            "SELECT confidence, poi_school_count, competitor_count_500m FROM geo.geo_grid_view WHERE h3_index = %s",
            (cell_1_h3,),
        ).fetchone()
        assert row_1 is not None
        assert float(row_1[0]) == pytest.approx(0.75)
        assert row_1[1] == 1
        assert row_1[2] == 1

        # 2. Single-sided NULL (POI absent, competitor present) -> confidence=NULL
        cell_2_id = _id("cell:poi_missing")
        cell_2_h3 = "89263064c2ff002"
        connection.execute(
            "INSERT INTO geo.h3_cells (geo_cell_id, h3_index, h3_resolution, admin_city, admin_district) VALUES (%s, %s, 9, 'Taipei', 'Zhongzheng')",
            (cell_2_id, cell_2_h3),
        )
        connection.execute(
            "INSERT INTO geo.competitor_stores (competitor_id, geo_cell_id, status, estimated_capacity, confidence) VALUES (%s, %s, 'active', 100, 0.75)",
            (_id("comp:2"), cell_2_id),
        )

        row_2 = connection.execute(
            "SELECT confidence, poi_school_count, competitor_count_500m FROM geo.geo_grid_view WHERE h3_index = %s",
            (cell_2_h3,),
        ).fetchone()
        assert row_2 is not None
        assert row_2[0] is None, f"Expected NULL confidence when POI is absent, got {row_2[0]}"
        assert row_2[1] == 0
        assert row_2[2] == 1

        # 3. Single-sided NULL (POI present with NULL confidence, competitor present) -> confidence=NULL
        cell_3_id = _id("cell:poi_unmeasured")
        cell_3_h3 = "89263064c2ff003"
        connection.execute(
            "INSERT INTO geo.h3_cells (geo_cell_id, h3_index, h3_resolution, admin_city, admin_district) VALUES (%s, %s, 9, 'Taipei', 'Zhongzheng')",
            (cell_3_id, cell_3_h3),
        )
        connection.execute(
            "INSERT INTO geo.pois (poi_id, geo_cell_id, poi_category, confidence) VALUES (%s, %s, 'market', NULL)",
            (_id("poi:3"), cell_3_id),
        )
        connection.execute(
            "INSERT INTO geo.competitor_stores (competitor_id, geo_cell_id, status, estimated_capacity, confidence) VALUES (%s, %s, 'active', 100, 0.75)",
            (_id("comp:3"), cell_3_id),
        )

        row_3 = connection.execute(
            "SELECT confidence FROM geo.geo_grid_view WHERE h3_index = %s",
            (cell_3_h3,),
        ).fetchone()
        assert row_3 is not None
        assert row_3[0] is None, f"Expected NULL confidence when POI confidence is NULL, got {row_3[0]}"

        # 4. Single-sided NULL (POI present, competitor absent) -> confidence=NULL
        cell_4_id = _id("cell:comp_missing")
        cell_4_h3 = "89263064c2ff004"
        connection.execute(
            "INSERT INTO geo.h3_cells (geo_cell_id, h3_index, h3_resolution, admin_city, admin_district) VALUES (%s, %s, 9, 'Taipei', 'Zhongzheng')",
            (cell_4_id, cell_4_h3),
        )
        connection.execute(
            "INSERT INTO geo.pois (poi_id, geo_cell_id, poi_category, confidence) VALUES (%s, %s, 'residential', 0.90)",
            (_id("poi:4"), cell_4_id),
        )

        row_4 = connection.execute(
            "SELECT confidence, competitor_count_500m FROM geo.geo_grid_view WHERE h3_index = %s",
            (cell_4_h3,),
        ).fetchone()
        assert row_4 is not None
        assert row_4[0] is None, f"Expected NULL confidence when competitor is absent, got {row_4[0]}"
        assert row_4[1] == 0

        # 5. Both absent -> confidence=NULL
        cell_5_id = _id("cell:both_absent")
        cell_5_h3 = "89263064c2ff005"
        connection.execute(
            "INSERT INTO geo.h3_cells (geo_cell_id, h3_index, h3_resolution, admin_city, admin_district) VALUES (%s, %s, 9, 'Taipei', 'Zhongzheng')",
            (cell_5_id, cell_5_h3),
        )

        row_5 = connection.execute(
            "SELECT confidence, data_quality_score FROM geo.geo_grid_view WHERE h3_index = %s",
            (cell_5_h3,),
        ).fetchone()
        assert row_5 is not None
        assert row_5[0] is None, f"Expected NULL confidence when both absent, got {row_5[0]}"
        assert float(row_5[1]) == pytest.approx(1.0)


def _legacy_candidate_site_view_oracle_sql(
    view_name: str = "model_ready.candidate_site_view_legacy_oracle",
) -> str:
    """Pre-change origin/dev (b0c38536) candidate_site_view SQL as a test-only oracle."""
    return f"""
CREATE OR REPLACE VIEW {view_name} AS
WITH authoritative_order_days AS (
    SELECT tenant.tenant_id, day.partition_date, day.run_ids
    FROM model_ready.geographic_order_utc_days AS day
    CROSS JOIN (
        SELECT DISTINCT tenant_id
        FROM core.stores
    ) AS tenant
),
transaction_source AS (
    SELECT
        store.tenant_id,
        txn.transaction_id,
        txn.store_id,
        txn.event_time,
        txn.observation_time,
        txn.ingested_at,
        txn.net_amount,
        geography.h3_res_9 AS h3_index,
        source.source_snapshot_ids,
        source.lineage_complete,
        greatest(
            txn.event_time,
            txn.observation_time,
            geography.valid_from
        ) AS source_available_at
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    INNER JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
       AND authority.source_kind = 'orders'
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND place.valid_from <= txn.event_time
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    (
                        (ingestion.status = 'SUCCEEDED'
                         AND ingestion.finished_at IS NOT NULL)
                        OR (ingestion.source_kind = 'orders'
                            AND ingestion.status <> 'SUCCEEDED'
                            AND ingestion.run_id IN (
                                SELECT run_id FROM model_ready.order_run_settlements
                            ))
                    )
                    AND (
                        lineage.canonical_table <> 'core.transactions'
                        OR (
                            lineage.projected_at >= txn.observation_time
                            AND txn.observation_time >= txn.event_time
                            AND txn.ingested_at >= txn.observation_time
                        )
                    )
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.transactions'
                    AND lineage.canonical_id = txn.transaction_id
                )
                OR
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS source ON TRUE
    WHERE txn.transaction_status = 'succeeded'
      AND txn.currency = 'TWD'
),
transaction_snapshot_source AS (
    SELECT
        source_txn.tenant_id,
        source_txn.transaction_id,
        source_txn.store_id,
        source_txn.event_time,
        source_txn.h3_index,
        snapshot_id
    FROM transaction_source AS source_txn
    CROSS JOIN LATERAL unnest(
        coalesce(source_txn.source_snapshot_ids, ARRAY[]::text[])
    ) AS snapshot_id
),
store_anchor AS (
    SELECT
        store.tenant_id,
        store.store_id,
        store.store_format_code AS target_format_code,
        store.opened_on,
        CASE
            WHEN store.opened_on IS NOT NULL
                THEN store.opened_on::timestamp AT TIME ZONE 'UTC'
            ELSE NULL
        END AS feature_cutoff_time,
        geography.latitude::double precision AS latitude,
        geography.longitude::double precision AS longitude,
        geography.geocode_confidence::double precision AS geocode_confidence,
        geography.h3_res_9 AS h3_index,
        identity_source.source_snapshot_ids AS identity_snapshot_ids,
        identity_source.identity_relation_count,
        identity_source.lineage_complete AS identity_lineage_complete,
        geography.valid_from AS identity_available_at
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.latitude,
            place.longitude,
            place.geocode_confidence,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND store.opened_on IS NOT NULL
          AND place.valid_from <=
                store.opened_on::timestamp AT TIME ZONE 'UTC'
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    LEFT JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            count(DISTINCT lineage.canonical_table) + 1
                AS identity_relation_count,
            (
                count(DISTINCT lineage.canonical_table) = 1
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS identity_source ON TRUE
),
evaluated AS (
    SELECT
        anchor.*,
        prior.prior_90d_cell_net_revenue,
        prior.prior_90d_cell_transaction_count,
        prior.prior_90d_cell_store_count,
        prior_snapshots.source_snapshot_ids AS prior_snapshot_ids,
        prior.lineage_complete AS prior_lineage_complete,
        prior.source_available_at AS prior_available_at,
        label.realized_90d_net_revenue,
        label.label_transaction_count,
        label_snapshots.source_snapshot_ids AS label_snapshot_ids,
        label.lineage_complete AS label_lineage_complete,
        label.source_available_at AS label_available_at,
        prior_coverage.covered_days AS prior_covered_days,
        prior_coverage.run_ids AS prior_run_ids,
        prior_coverage.source_available_at AS prior_run_available_at,
        label_coverage.covered_days AS label_covered_days,
        label_coverage.run_ids AS label_run_ids,
        label_coverage.source_available_at AS label_run_available_at
    FROM store_anchor AS anchor
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS prior_90d_cell_net_revenue,
            count(*)::bigint AS prior_90d_cell_transaction_count,
            count(DISTINCT source_txn.store_id)::integer
                AS prior_90d_cell_store_count,
            (
                count(*) > 0
                AND bool_and(
                    source_txn.lineage_complete
                    AND source_txn.source_available_at <= anchor.feature_cutoff_time
                )
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = anchor.tenant_id
          AND source_txn.h3_index = anchor.h3_index
          AND source_txn.store_id <> anchor.store_id
          AND source_txn.event_time >=
                anchor.feature_cutoff_time - interval '91 days'
          AND source_txn.event_time <
                anchor.feature_cutoff_time - interval '1 day'
    ) AS prior ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = anchor.tenant_id
          AND snapshot.h3_index = anchor.h3_index
          AND snapshot.store_id <> anchor.store_id
          AND snapshot.event_time >=
                anchor.feature_cutoff_time - interval '91 days'
          AND snapshot.event_time <
                anchor.feature_cutoff_time - interval '1 day'
    ) AS prior_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS realized_90d_net_revenue,
            count(*)::bigint AS label_transaction_count,
            (
                count(*) = 0
                OR bool_and(source_txn.lineage_complete)
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = anchor.tenant_id
          AND source_txn.store_id = anchor.store_id
          AND source_txn.event_time >= anchor.feature_cutoff_time
          AND source_txn.event_time <
                anchor.feature_cutoff_time + interval '90 days'
    ) AS label ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = anchor.tenant_id
          AND snapshot.store_id = anchor.store_id
          AND snapshot.event_time >= anchor.feature_cutoff_time
          AND snapshot.event_time <
                anchor.feature_cutoff_time + interval '90 days'
    ) AS label_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC')
                AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = anchor.tenant_id
          AND day.partition_date >= anchor.opened_on - 91
          AND day.partition_date < anchor.opened_on - 1
    ) AS prior_coverage ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC')
                AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = anchor.tenant_id
          AND day.partition_date >= anchor.opened_on
          AND day.partition_date < anchor.opened_on + 90
    ) AS label_coverage ON TRUE
),
materialized AS (
    SELECT
        evaluated.*,
        greatest(
            identity_available_at,
            prior_available_at,
            prior_run_available_at
        ) AS feature_snapshot_time,
        CASE
            WHEN opened_on IS NULL THEN NULL
            ELSE greatest(
                feature_cutoff_time + interval '90 days',
                label_available_at,
                label_run_available_at
            )
        END AS label_maturity_time,
        provenance.source_snapshot_ids
    FROM evaluated
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM (
            SELECT unnest(
                coalesce(evaluated.identity_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.prior_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.label_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
        ) AS snapshots
    ) AS provenance ON TRUE
)
SELECT
    'candidate_site_view'::text AS view_name,
    'candidate-site-view-v2'::text AS view_version,
    concat(tenant_id::text, ':', store_id::text) AS entity_id,
    tenant_id,
    store_id,
    target_format_code,
    opened_on,
    feature_cutoff_time,
    feature_snapshot_time,
    feature_cutoff_time AS prediction_origin_time,
    label_maturity_time,
    identity_available_at AS feature_identity_available_at,
    prior_available_at AS feature_transaction_available_at,
    prior_run_available_at AS feature_partition_available_at,
    90::integer AS label_horizon_days,
    realized_90d_net_revenue,
    label_transaction_count,
    latitude,
    longitude,
    geocode_confidence,
    h3_index,
    prior_90d_cell_net_revenue,
    prior_90d_cell_transaction_count,
    prior_90d_cell_store_count,
    prior_run_ids AS feature_run_ids,
    label_run_ids,
    source_snapshot_ids,
    CASE
        WHEN identity_lineage_complete
         AND prior_lineage_complete
         AND label_lineage_complete
         AND prior_covered_days = 90
         AND label_covered_days = 90
            THEN 1.0
        ELSE 0.0
    END::double precision AS data_quality_score,
    CASE
        WHEN geocode_confidence IS NOT NULL THEN least(geocode_confidence, 1.0)::double precision
        ELSE NULL
    END AS confidence,
    (
        opened_on IS NOT NULL
        AND target_format_code IS NOT NULL
        AND h3_index IS NOT NULL
        AND latitude IS NOT NULL
        AND longitude IS NOT NULL
        AND identity_relation_count = 2
        AND identity_lineage_complete
        AND identity_available_at <= feature_cutoff_time
        AND prior_covered_days = 90
        AND prior_lineage_complete
        AND prior_available_at <= feature_cutoff_time
        AND prior_run_available_at <= feature_cutoff_time
        AND feature_snapshot_time <= feature_cutoff_time
        AND prior_90d_cell_transaction_count > 0
        AND label_covered_days = 90
        AND label_lineage_complete
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND cardinality(source_snapshot_ids) > 0
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN opened_on IS NULL THEN 'OPENED_ON_MISSING'
        WHEN target_format_code IS NULL THEN 'TARGET_FORMAT_MISSING'
        WHEN h3_index IS NULL OR latitude IS NULL OR longitude IS NULL
            THEN 'GEO_IDENTITY_MISSING'
        WHEN identity_relation_count <> 2 OR NOT identity_lineage_complete
            THEN 'IDENTITY_LINEAGE_INCOMPLETE'
        WHEN identity_available_at > feature_cutoff_time
            THEN 'IDENTITY_NOT_POINT_IN_TIME'
        WHEN prior_covered_days <> 90 THEN 'PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT prior_lineage_complete
          OR prior_available_at > feature_cutoff_time
          OR prior_run_available_at > feature_cutoff_time
          OR feature_snapshot_time > feature_cutoff_time
            THEN 'PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_90d_cell_transaction_count = 0
            THEN 'PRIOR_CELL_HISTORY_MISSING'
        WHEN label_covered_days <> 90 THEN 'LABEL_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT label_lineage_complete THEN 'LABEL_LINEAGE_INCOMPLETE'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        WHEN cardinality(source_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        ELSE NULL
    END AS exclusion_reason
FROM materialized
"""


def _legacy_heatzone_training_view_oracle_sql(
    view_name: str = "model_ready.heatzone_training_view_legacy_oracle",
) -> str:
    """Pre-change origin/dev (1159b5cd) heatzone_training_view SQL as a test-only oracle."""
    return f"""
CREATE OR REPLACE VIEW {view_name} AS
WITH authoritative_order_days AS (
    SELECT tenant.tenant_id, day.partition_date, day.run_ids
    FROM model_ready.geographic_order_utc_days AS day
    CROSS JOIN (
        SELECT DISTINCT tenant_id
        FROM core.stores
    ) AS tenant
),
store_source AS (
    SELECT
        store.tenant_id,
        store.store_id,
        store.opened_on,
        identity_source.source_snapshot_ids,
        identity_source.identity_relation_count,
        identity_source.lineage_complete
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id::text
                ORDER BY lineage.source_snapshot_id::text
            ) AS source_snapshot_ids,
            count(DISTINCT lineage.canonical_table) AS identity_relation_count,
            (
                count(DISTINCT lineage.canonical_table) = 1
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
                )
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND lineage.canonical_table = 'core.stores'
          AND lineage.canonical_id = store.store_id
    ) AS identity_source ON TRUE
    WHERE store.opened_on IS NOT NULL
),
transaction_source AS (
    SELECT
        store.tenant_id,
        txn.transaction_id,
        txn.store_id,
        txn.event_time,
        txn.observation_time,
        txn.ingested_at,
        txn.net_amount,
        geography.h3_res_9 AS h3_index,
        source.source_snapshot_ids,
        source.lineage_complete,
        -- Point-in-time availability is source time (when the order happened
        -- and was observed at the source, under the as-of store geography),
        -- never platform ingestion/projection time, so backfilled history is
        -- admitted exactly like history loaded as it happened.
        greatest(
            txn.event_time,
            txn.observation_time,
            geography.valid_from
        ) AS source_available_at
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    INNER JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
       AND authority.source_kind = 'orders'
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND place.valid_from <= txn.event_time
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    (
                        (ingestion.status = 'SUCCEEDED'
                         AND ingestion.finished_at IS NOT NULL)
                        -- Orders projected by a run that never succeeded count
                        -- only once the shared settlement relation admits it.
                        OR (ingestion.source_kind = 'orders'
                            AND ingestion.status <> 'SUCCEEDED'
                            AND ingestion.run_id IN (
                                SELECT run_id FROM model_ready.order_run_settlements
                            ))
                    )
                    AND (
                        lineage.canonical_table <> 'core.transactions'
                        OR (
                            lineage.projected_at >= txn.observation_time
                            AND txn.observation_time >= txn.event_time
                            AND txn.ingested_at >= txn.observation_time
                        )
                    )
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.transactions'
                    AND lineage.canonical_id = txn.transaction_id
                )
                OR
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS source ON TRUE
    WHERE txn.transaction_status = 'succeeded'
      AND txn.currency = 'TWD'
      AND geography.h3_res_9 IS NOT NULL
),
transaction_snapshot_source AS (
    SELECT
        source_txn.tenant_id,
        source_txn.transaction_id,
        source_txn.store_id,
        source_txn.event_time,
        source_txn.h3_index,
        snapshot_id
    FROM transaction_source AS source_txn
    CROSS JOIN LATERAL unnest(
        coalesce(source_txn.source_snapshot_ids, ARRAY[]::text[])
    ) AS snapshot_id
),
cell_origin AS (
    SELECT
        store_source.tenant_id,
        geography.h3_res_9 AS h3_index,
        day.partition_date AS origin_date,
        day.partition_date::timestamp AT TIME ZONE 'UTC'
            AS feature_cutoff_time,
        min(geography.city) AS admin_city,
        min(geography.district) AS admin_district,
        avg(geography.latitude)::double precision AS cell_latitude,
        avg(geography.longitude)::double precision AS cell_longitude,
        avg(geography.geocode_confidence)::double precision
            AS average_geocode_confidence,
        count(DISTINCT store_source.store_id)::integer
            AS prior_opened_store_count,
        bool_and(
            store_source.identity_relation_count = 1
            AND store_source.lineage_complete
            AND geography_run.status = 'SUCCEEDED'
            AND geography_run.finished_at IS NOT NULL
            AND geography.valid_from <
                day.partition_date::timestamp AT TIME ZONE 'UTC'
        ) AS identity_lineage_complete,
        -- Each opened store's identity exists at the source from its as-of
        -- place geography valid_from (the source place createdAt).
        max(geography.valid_from) AS identity_available_at,
        array_agg(
            DISTINCT snapshot_id
            ORDER BY snapshot_id
        ) AS identity_snapshot_ids
    FROM authoritative_order_days AS day
    INNER JOIN store_source
        ON store_source.tenant_id = day.tenant_id
       AND store_source.opened_on < day.partition_date
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.city,
            place.district,
            place.latitude,
            place.longitude,
            place.geocode_confidence,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store_source.tenant_id
          AND place.store_id = store_source.store_id
          AND place.valid_from <=
                day.partition_date::timestamp AT TIME ZONE 'UTC'
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    CROSS JOIN LATERAL unnest(
        array_append(
            coalesce(store_source.source_snapshot_ids, ARRAY[]::text[]),
            geography.source_snapshot_id::text
        )
    ) AS snapshot_id
    WHERE geography.h3_res_9 IS NOT NULL
    GROUP BY
        store_source.tenant_id,
        geography.h3_res_9,
        day.partition_date
),
evaluated AS (
    SELECT
        origin.*,
        prior.prior_28d_cell_net_revenue,
        prior.prior_90d_cell_net_revenue,
        prior.prior_28d_transaction_count,
        prior.prior_90d_transaction_count,
        prior.prior_90d_transaction_days,
        prior_snapshots.source_snapshot_ids AS prior_snapshot_ids,
        prior.lineage_complete AS prior_lineage_complete,
        prior.source_available_at AS prior_available_at,
        label.realized_28d_cell_net_revenue,
        label.label_transaction_count,
        label_snapshots.source_snapshot_ids AS label_snapshot_ids,
        label.lineage_complete AS label_lineage_complete,
        label.source_available_at AS label_available_at,
        prior_coverage.covered_days AS prior_covered_days,
        prior_coverage.run_ids AS prior_run_ids,
        prior_coverage.source_available_at AS prior_run_available_at,
        label_coverage.covered_days AS label_covered_days,
        label_coverage.run_ids AS label_run_ids,
        label_coverage.source_available_at AS label_run_available_at
    FROM cell_origin AS origin
    LEFT JOIN LATERAL (
        SELECT
            coalesce(
                sum(source_txn.net_amount)
                FILTER (
                    WHERE source_txn.event_time >=
                        origin.feature_cutoff_time - interval '29 days'
                ),
                0
            )::double precision AS prior_28d_cell_net_revenue,
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS prior_90d_cell_net_revenue,
            count(*)
                FILTER (
                    WHERE source_txn.event_time >=
                        origin.feature_cutoff_time - interval '29 days'
                )::bigint AS prior_28d_transaction_count,
            count(*)::bigint AS prior_90d_transaction_count,
            count(
                DISTINCT (source_txn.event_time AT TIME ZONE 'UTC')::date
            )::integer AS prior_90d_transaction_days,
            (
                count(*) > 0
                AND bool_and(
                    source_txn.lineage_complete
                    AND source_txn.source_available_at <
                        origin.feature_cutoff_time
                )
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        -- Shift the 90-day (and nested 28-day) prior windows to end at
        -- cutoff - 1d so every prior day's closed_order_segments EOF can finish
        -- strictly before feature_cutoff_time.
        WHERE source_txn.tenant_id = origin.tenant_id
          AND source_txn.h3_index = origin.h3_index
          AND source_txn.event_time >=
                origin.feature_cutoff_time - interval '91 days'
          AND source_txn.event_time <
                origin.feature_cutoff_time - interval '1 day'
    ) AS prior ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = origin.tenant_id
          AND snapshot.h3_index = origin.h3_index
          AND snapshot.event_time >=
                origin.feature_cutoff_time - interval '91 days'
          AND snapshot.event_time <
                origin.feature_cutoff_time - interval '1 day'
    ) AS prior_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS realized_28d_cell_net_revenue,
            count(*)::bigint AS label_transaction_count,
            (
                count(*) = 0
                OR bool_and(source_txn.lineage_complete)
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = origin.tenant_id
          AND source_txn.h3_index = origin.h3_index
          AND source_txn.event_time >= origin.feature_cutoff_time
          AND source_txn.event_time <
                origin.feature_cutoff_time + interval '28 days'
    ) AS label ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = origin.tenant_id
          AND snapshot.h3_index = origin.h3_index
          AND snapshot.event_time >= origin.feature_cutoff_time
          AND snapshot.event_time <
                origin.feature_cutoff_time + interval '28 days'
    ) AS label_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            -- A UTC order day is available at the source once it closes.
            max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC')
                AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = origin.tenant_id
          AND day.partition_date >= origin.origin_date - 91
          AND day.partition_date < origin.origin_date - 1
    ) AS prior_coverage ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC')
                AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = origin.tenant_id
          AND day.partition_date >= origin.origin_date
          AND day.partition_date < origin.origin_date + 28
    ) AS label_coverage ON TRUE
),
materialized AS (
    SELECT
        evaluated.*,
        greatest(
            identity_available_at,
            prior_available_at,
            prior_run_available_at
        ) AS feature_snapshot_time,
        greatest(
            feature_cutoff_time + interval '28 days',
            label_available_at,
            label_run_available_at
        ) AS label_maturity_time,
        provenance.source_snapshot_ids
    FROM evaluated
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM (
            SELECT unnest(
                coalesce(evaluated.identity_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.prior_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.label_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
        ) AS snapshots
    ) AS provenance ON TRUE
)
SELECT
    'heatzone_training_view'::text AS view_name,
    'heatzone-training-view-v2'::text AS view_version,
    concat(tenant_id::text, ':', h3_index, ':', origin_date::text) AS entity_id,
    tenant_id,
    h3_index,
    9::integer AS h3_resolution,
    origin_date,
    feature_cutoff_time,
    feature_snapshot_time,
    feature_cutoff_time AS prediction_origin_time,
    label_maturity_time,
    identity_available_at AS feature_identity_available_at,
    prior_available_at AS feature_transaction_available_at,
    prior_run_available_at AS feature_partition_available_at,
    28::integer AS label_horizon_days,
    realized_28d_cell_net_revenue,
    label_transaction_count,
    cell_latitude,
    cell_longitude,
    average_geocode_confidence,
    prior_opened_store_count,
    prior_28d_cell_net_revenue,
    prior_90d_cell_net_revenue,
    prior_28d_transaction_count,
    prior_90d_transaction_count,
    prior_90d_transaction_days,
    admin_city,
    admin_district,
    prior_run_ids AS feature_run_ids,
    label_run_ids,
    source_snapshot_ids,
    CASE
        WHEN identity_lineage_complete
         AND prior_lineage_complete
         AND label_lineage_complete
         AND prior_covered_days = 90
         AND label_covered_days = 28
            THEN 1.0
        ELSE 0.0
    END::double precision AS data_quality_score,
    CASE
        WHEN average_geocode_confidence IS NOT NULL THEN least(average_geocode_confidence, 1.0)::double precision
        ELSE NULL
    END AS confidence,
    (
        h3_index IS NOT NULL
        AND cell_latitude IS NOT NULL
        AND cell_longitude IS NOT NULL
        AND identity_lineage_complete
        AND identity_available_at < feature_cutoff_time
        AND prior_covered_days = 90
        AND prior_lineage_complete
        AND prior_available_at < feature_cutoff_time
        AND prior_run_available_at < feature_cutoff_time
        AND feature_snapshot_time < feature_cutoff_time
        AND prior_90d_transaction_count > 0
        AND label_covered_days = 28
        AND label_lineage_complete
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND cardinality(source_snapshot_ids) > 0
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN h3_index IS NULL OR cell_latitude IS NULL OR cell_longitude IS NULL
            THEN 'GEO_IDENTITY_MISSING'
        WHEN NOT identity_lineage_complete
          OR identity_available_at >= feature_cutoff_time
            THEN 'IDENTITY_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_covered_days <> 90 THEN 'PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT prior_lineage_complete
          OR prior_available_at >= feature_cutoff_time
          OR prior_run_available_at >= feature_cutoff_time
          OR feature_snapshot_time >= feature_cutoff_time
            THEN 'PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_90d_transaction_count = 0 THEN 'PRIOR_CELL_HISTORY_MISSING'
        WHEN label_covered_days <> 28 THEN 'LABEL_28D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT label_lineage_complete THEN 'LABEL_LINEAGE_INCOMPLETE'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        WHEN cardinality(source_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        ELSE NULL
    END AS exclusion_reason
FROM materialized
"""


def _install_sitescore_indexes(connection) -> None:
    """Apply production indexes relevant to candidate_site_view."""
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_stores_tenant_status
            ON core.stores(tenant_id, store_status);
        CREATE INDEX IF NOT EXISTS idx_transactions_store_time
            ON core.transactions(store_id, event_time);
        CREATE INDEX IF NOT EXISTS ix_data_plane_runs_partition
            ON data_plane.ingestion_runs(source_kind, partition_key, started_at DESC);
        CREATE INDEX IF NOT EXISTS ix_data_plane_lineage_run
            ON data_plane.canonical_lineage(run_id, source_kind);
        CREATE INDEX IF NOT EXISTS ix_data_plane_lineage_tenant
            ON data_plane.canonical_lineage(tenant_id, canonical_table, canonical_id);
        CREATE INDEX IF NOT EXISTS ix_data_plane_place_geography_pit
            ON data_plane.place_geography(tenant_id, store_id, valid_from DESC, observed_at DESC);
        """
    )


def _walk_plan(node: dict[str, Any]):
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan(child)


def _pin_pg16_benchmark_settings(connection) -> dict[str, str]:
    """Pin PostgreSQL 16 settings so A/B timings, temp spills, and clocks match."""
    connection.execute("SET work_mem = '4MB'")
    connection.execute("SET timezone = 'UTC'")
    connection.execute("SET jit = off")
    version = str(connection.execute("SHOW server_version").fetchone()[0])
    work_mem = str(connection.execute("SHOW work_mem").fetchone()[0])
    tz = str(connection.execute("SHOW timezone").fetchone()[0])
    jit = str(connection.execute("SHOW jit").fetchone()[0])
    assert version.startswith("16."), f"Expected PostgreSQL 16.x, got {version!r}"
    assert work_mem == "4MB", f"Expected work_mem='4MB', got {work_mem!r}"
    assert tz == "UTC", f"Expected timezone='UTC', got {tz!r}"
    assert jit == "off", f"Expected jit='off', got {jit!r}"
    return {
        "server_version": version,
        "work_mem": work_mem,
        "timezone": tz,
        "jit": jit,
    }


def _summarize_explain_plan(explained: dict[str, Any]) -> dict[str, Any]:
    """Summarize buffers and actual CTE scan counts across the whole plan tree."""
    root = explained["Plan"]
    cte_scans: dict[str, dict[str, Any]] = {}
    order_proof_loops: list[int] = []
    for node in _walk_plan(root):
        if node.get("Node Type") == "CTE Scan":
            cte_name = str(node.get("CTE Name") or "")
            entry = cte_scans.setdefault(
                cte_name,
                {"nodes": 0, "loops": [], "total_scans": 0, "total_actual_rows": 0},
            )
            entry["nodes"] += 1
            loops = int(node.get("Actual Loops", 0))
            entry["loops"].append(loops)
            entry["total_scans"] += loops
            entry["total_actual_rows"] += int(node.get("Actual Rows", 0)) * loops
        if node.get("Alias") == "order_calendar_day_proofs":
            order_proof_loops.append(int(node.get("Actual Loops", 0)))

    def _total(name: str) -> int:
        return int(cte_scans.get(name, {}).get("total_scans", 0))

    return {
        "planning_time_ms": explained.get("Planning Time"),
        "execution_time_ms": explained.get("Execution Time"),
        "shared_hit_blocks": root.get("Shared Hit Blocks", 0),
        "shared_read_blocks": root.get("Shared Read Blocks", 0),
        "temp_read_blocks": root.get("Temp Read Blocks", 0),
        "temp_written_blocks": root.get("Temp Written Blocks", 0),
        "cte_scans": cte_scans,
        "order_calendar_day_proofs_loops": order_proof_loops,
        "order_calendar_day_proofs_total_scans": sum(order_proof_loops),
        "order_day_coverage_total_scans": (
            _total("authoritative_order_days") + _total("materialized_order_days")
        ),
        "transaction_source_total_scans": _total("transaction_source"),
        "transaction_snapshot_source_total_scans": _total("transaction_snapshot_source"),
        "transaction_day_snapshots_total_scans": _total("transaction_day_snapshots"),
        "materialized_order_days_total_scans": _total("materialized_order_days"),
    }


@contextmanager
def _fixed_clock(connection):
    """Hold CURRENT_TIMESTAMP still so both view versions are judged at one instant.

    Inventory opens its own transaction; inside this one it is a savepoint, so a
    cancelled statement rolls back without moving the clock.
    """
    with connection.transaction():
        clock = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        yield clock
        assert connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0] == clock


def _install_legacy_view(client, relation: str, legacy_sql: str) -> str:
    """Put a pre-change view behind the official relation name and registry row."""
    legacy_sha = hashlib.sha256(legacy_sql.encode("utf-8")).hexdigest()
    client.execute(legacy_sql)
    client.execute(
        "UPDATE model_ready.view_contracts SET installer_sha256 = ? WHERE relation_name = ?",
        (legacy_sha, relation),
    )
    return legacy_sha


def _install_legacy_candidate_site_view(client) -> str:
    relation = "model_ready.candidate_site_view"
    return _install_legacy_view(client, relation, _legacy_candidate_site_view_oracle_sql(relation))


def _install_legacy_heatzone_training_view(client) -> str:
    relation = "model_ready.heatzone_training_view"
    return _install_legacy_view(client, relation, _legacy_heatzone_training_view_oracle_sql(relation))


def _run_instrumented_inventory(
    client: _PsycopgInstallationClient,
    spec,
    *,
    timeout_ms: int = INVENTORY_STATEMENT_TIMEOUT_MS,
    via_release: bool = False,
) -> dict[str, Any]:
    """Run official PostgresModelReadySource/BoundedModelTrainingRelease inventory with phase timings."""
    import time

    source = PostgresModelReadySource(client, inventory_timeout_ms=timeout_ms)
    orig_read_contract = source._read_contract
    orig_query_one = client.query_one
    phase_events: list[dict[str, Any]] = []
    captured_stats: list[tuple[str, tuple[Any, ...]]] = []
    timeout_settings: list[str] = []

    def timed_read_contract(s, *, client=None):
        t0_ns = time.perf_counter()
        try:
            res = orig_read_contract(s, client=client)
        except Exception as exc:
            phase_events.append(
                {
                    "phase": "read_contract_error",
                    "elapsed_ms": (time.perf_counter() - t0_ns) * 1000,
                    "sqlstate": getattr(exc, "sqlstate", None),
                    "error": type(exc).__name__,
                }
            )
            raise
        phase_events.append(
            {
                "phase": "read_contract",
                "elapsed_ms": (time.perf_counter() - t0_ns) * 1000,
            }
        )
        return res

    def timed_query_one(sql, params=()):
        if "set_config('statement_timeout'" in sql and params:
            timeout_settings.append(str(params[0]))
        if not sql.startswith("WITH scoped AS MATERIALIZED"):
            return orig_query_one(sql, params)
        captured_stats.append((sql, params))
        t0_ns = time.perf_counter()
        try:
            res = orig_query_one(sql, params)
        except Exception as exc:
            phase_events.append(
                {
                    "phase": "stats_sql_error",
                    "elapsed_ms": (time.perf_counter() - t0_ns) * 1000,
                    "sqlstate": getattr(exc, "sqlstate", None),
                    "error": type(exc).__name__,
                }
            )
            raise
        phase_events.append(
            {
                "phase": "stats_sql",
                "elapsed_ms": (time.perf_counter() - t0_ns) * 1000,
            }
        )
        return res

    source._read_contract = timed_read_contract  # type: ignore[method-assign]
    client.query_one = timed_query_one  # type: ignore[method-assign]
    t0_all = time.perf_counter()
    result = None
    error: BaseException | None = None
    try:
        if via_release:
            release = BoundedModelTrainingRelease(
                source=source,
                service=None,  # type: ignore[arg-type]
                artifact_store=None,  # type: ignore[arg-type]
                git_sha="test",
                actor="test",
            )
            result = release.inventory(spec)
        else:
            result = source.inventory(spec)
    except Exception as exc:
        error = exc
    finally:
        total_ms = (time.perf_counter() - t0_all) * 1000
        source._read_contract = orig_read_contract  # type: ignore[method-assign]
        client.query_one = orig_query_one  # type: ignore[method-assign]

    return {
        "inventory_timeout_ms": source.inventory_timeout_ms,
        "result": result,
        "error": error,
        "phase_events": phase_events,
        "captured_stats": captured_stats,
        "timeout_settings": timeout_settings,
        "total_inventory_ms": total_ms,
    }


def _seed_sitescore_benchmark_dataset(
    connection,
    *,
    start_day: date,
    num_days: int,
    num_tenants: int,
    stores_per_tenant: int,
    txns_per_store: int,
    extra_store_lineage_per_store: int,
    include_edge_cases: bool,
    candidate_open_offset: int = 110,
    cells_per_tenant: int = 16,
    txn_day_stride: int = 1,
) -> dict[str, Any]:
    """Seed an isolated multi-tenant, multi-day, high-duplicate-lineage geo dataset."""
    place_run = _id("run:place:bench")
    total_stores = num_tenants * stores_per_tenant
    connection.execute(
        """
        INSERT INTO data_plane.ingestion_runs (
            run_id, source_database, source_kind, partition_key, status,
            processed_count, valid_loaded, quarantined_count,
            reconciled, partition_complete, started_at, finished_at
        ) VALUES (
            %s, 'fongniao_prod', 'place', '2025-01-01', 'SUCCEEDED',
            %s, %s, 0, TRUE, TRUE, '2024-12-01 00:00:00Z', '2024-12-01 00:05:00Z'
        )
        """,
        (place_run, total_stores, total_stores),
    )

    day_runs: dict[date, UUID] = {}
    run_rows = []
    for offset in range(num_days):
        day = start_day + timedelta(days=offset)
        rid = _id(f"run:order:{day.isoformat()}")
        day_runs[day] = rid
        ws = _at(day, 0)
        we = ws + timedelta(days=1)
        run_rows.append(
            (
                rid,
                "fongniao_prod",
                "orders",
                day.isoformat(),
                "SUCCEEDED",
                100,
                100,
                0,
                True,
                True,
                ws,
                we,
                we + timedelta(minutes=1),
                we + timedelta(minutes=5),
            )
        )

    unsettled_day = date(2099, 1, 5)
    unsettled_run = _id("run:order:unsettled-fail")
    if include_edge_cases:
        settled_fail_day = start_day + timedelta(days=10)
        settled_fail_ws = _at(settled_fail_day, 0)
        settled_fail_we = settled_fail_ws + timedelta(days=1)
        run_rows.append(
            (
                _id("run:order:settled-empty-fail"),
                "fongniao_prod",
                "orders",
                settled_fail_day.isoformat(),
                "FAILED",
                0,
                0,
                0,
                False,
                False,
                settled_fail_ws,
                settled_fail_we,
                settled_fail_ws + timedelta(minutes=1),
                settled_fail_ws + timedelta(minutes=2),
            )
        )
        run_rows.append(
            (
                unsettled_run,
                "fongniao_prod",
                "orders",
                unsettled_day.isoformat(),
                "FAILED",
                1,
                1,
                0,
                False,
                False,
                _at(unsettled_day, 0),
                _at(unsettled_day + timedelta(days=1), 0),
                _at(unsettled_day + timedelta(days=1), 1),
                _at(unsettled_day + timedelta(days=1), 2),
            )
        )

    with connection.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO data_plane.ingestion_runs (
                run_id, source_database, source_kind, partition_key, status,
                processed_count, valid_loaded, quarantined_count,
                reconciled, partition_complete, window_start, window_end,
                started_at, finished_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            run_rows,
        )

    store_rows, geo_rows, lin_rows, txn_rows, auth_rows = [], [], [], [], []
    vf = datetime(2024, 12, 1, tzinfo=UTC)
    candidate_open = start_day + timedelta(days=candidate_open_offset)
    shared_h3 = "89263064c20ffff"

    for t in range(num_tenants):
        tid = _id(f"tenant:{t}")
        for s in range(stores_per_tenant):
            sid = _id(f"store:{t}:{s}")
            if include_edge_cases and t == 0 and s == 3:
                h3 = "89263064c27ffff"
            elif include_edge_cases and t == 0 and s == 7:
                h3 = "89263064c28ffff"
            elif include_edge_cases:
                h3 = shared_h3 if s < max(10, stores_per_tenant // 2) else f"89263064c2{s % 5}ffff"
            else:
                # Realistic H3 res-9 spread (~5 stores per cell) so the 180s
                # baseline timeout reproduces full-table LATERAL rescans
                # without cramming 40 stores into a single hexagon.
                h3 = f"89263064c{(s % cells_per_tenant):02x}ffff"

            if include_edge_cases and t == 0 and s == 0:
                opened = None
            elif include_edge_cases and t == 0 and s == 1:
                opened = candidate_open
            elif include_edge_cases and t == 0 and s == 2:
                opened = candidate_open
            elif include_edge_cases and t == 0 and s == 3:
                opened = candidate_open
            elif include_edge_cases and t == 0 and s == 4:
                opened = candidate_open
            elif include_edge_cases and t == 0 and s == 5:
                opened = date(2099, 1, 1)
            elif s < stores_per_tenant // 2:
                opened = start_day
            else:
                opened = candidate_open + timedelta(days=s % 10)

            store_rows.append((sid, tid, "open", "express", opened, f"src-{t}-{s}"))
            if not (include_edge_cases and t == 0 and s == 1):
                geo_rows.append(
                    (
                        _id(f"geo:{t}:{s}"),
                        f"src-{t}-{s}",
                        tid,
                        sid,
                        "Taipei",
                        "Xinyi",
                        25.03,
                        121.56,
                        0.95,
                        h3,
                        place_run,
                        vf,
                        vf + timedelta(hours=1),
                    )
                )
            if not (include_edge_cases and t == 0 and s == 3):
                lin_rows.append(
                    (
                        _id(f"store-snap:{t}:{s}"),
                        "place",
                        f"src-{t}-{s}",
                        place_run,
                        tid,
                        "core.stores",
                        sid,
                        vf + timedelta(hours=1),
                    )
                )
                for dup in range(extra_store_lineage_per_store):
                    lin_rows.append(
                        (
                            _id(f"store-snap-dup:{t}:{s}:{dup}"),
                            "place",
                            f"src-{t}-{s}",
                            place_run,
                            tid,
                            "core.stores",
                            sid,
                            vf + timedelta(hours=1, minutes=dup + 1),
                        )
                    )

            if include_edge_cases and t == 0 and s == 2:
                continue

            if include_edge_cases and t == 0 and s == 5:
                et = _at(unsettled_day, 12)
                txid = _id("txn:unsettled:0")
                tsnap = _id("txn-snap:unsettled:0")
                txn_rows.append((txid, sid, et, et, et, 99.0, "TWD", "succeeded"))
                auth_rows.append((txid, "orders", tsnap))
                lin_rows.append(
                    (
                        tsnap,
                        "orders",
                        "ord-unsettled-0",
                        unsettled_run,
                        tid,
                        "core.transactions",
                        txid,
                        et,
                    )
                )
                continue

            for k in range(txns_per_store):
                d_off = (k * txn_day_stride) % num_days
                day = start_day + timedelta(days=d_off)
                if include_edge_cases and t == 0 and s == 1 and day < candidate_open:
                    day = candidate_open + timedelta(days=k % 60)
                et = _at(day, 12) + timedelta(seconds=k)
                txid = _id(f"txn:{t}:{s}:{k}")
                tsnap = _id(f"txn-snap:{t}:{s}:{k}")
                txn_rows.append((txid, sid, et, et, et, 150.0 + (k % 5), "TWD", "succeeded"))
                auth_rows.append((txid, "orders", tsnap))
                if not (include_edge_cases and t == 0 and s == 7 and k == 0):
                    lin_rows.append(
                        (
                            tsnap,
                            "orders",
                            f"ord-{t}-{s}-{k}",
                            day_runs[day],
                            tid,
                            "core.transactions",
                            txid,
                            et,
                        )
                    )

    if include_edge_cases:
        t0 = _id("tenant:0")
        incumbent_t0 = _id("store:0:6")
        boundary_store = _id("store:0:4")
        cutoff = _at(candidate_open, 0)
        boundary_specs = [
            ("prior-in-start", incumbent_t0, cutoff - timedelta(days=91), 11.0, "TWD", "succeeded", start_day + timedelta(days=19)),
            ("prior-out-before", incumbent_t0, cutoff - timedelta(days=91, microseconds=1), 13.0, "TWD", "succeeded", start_day + timedelta(days=18)),
            ("prior-in-end", incumbent_t0, cutoff - timedelta(days=1, microseconds=1), 17.0, "TWD", "succeeded", start_day + timedelta(days=108)),
            ("prior-out-end", incumbent_t0, cutoff - timedelta(days=1), 19.0, "TWD", "succeeded", start_day + timedelta(days=109)),
            ("prior-out-gap", incumbent_t0, cutoff - timedelta(microseconds=1), 23.0, "TWD", "succeeded", start_day + timedelta(days=109)),
            ("label-in-start", boundary_store, cutoff, 29.0, "TWD", "succeeded", candidate_open),
            ("label-in-end", boundary_store, cutoff + timedelta(days=90) - timedelta(microseconds=1), 31.0, "TWD", "succeeded", candidate_open + timedelta(days=89)),
            ("label-out-end", boundary_store, cutoff + timedelta(days=90), 37.0, "TWD", "succeeded", candidate_open + timedelta(days=90)),
            ("ignored-currency", boundary_store, cutoff + timedelta(days=1), 999.0, "USD", "succeeded", candidate_open + timedelta(days=1)),
            ("ignored-status", boundary_store, cutoff + timedelta(days=2), 999.0, "TWD", "failed", candidate_open + timedelta(days=2)),
        ]
        for name, sid, et, amt, currency, status, run_day in boundary_specs:
            txid = _id(f"txn:boundary:{name}")
            tsnap = _id(f"txn-snap:boundary:{name}")
            txn_rows.append((txid, sid, et, et, et, amt, currency, status))
            auth_rows.append((txid, "orders", tsnap))
            lin_rows.append((tsnap, "orders", f"ord-b-{name}", day_runs[run_day], t0, "core.transactions", txid, et))

    with connection.cursor() as cur:
        with cur.copy(
            "COPY core.stores (store_id, tenant_id, store_status, store_format_code, opened_on, source_store_id) FROM STDIN"
        ) as copy:
            for row in store_rows:
                copy.write_row(row)
        with cur.copy(
            "COPY data_plane.place_geography (source_snapshot_id, source_id, tenant_id, store_id, city, district, latitude, longitude, geocode_confidence, h3_res_9, run_id, valid_from, observed_at) FROM STDIN"
        ) as copy:
            for row in geo_rows:
                copy.write_row(row)
        with cur.copy(
            "COPY core.transactions (transaction_id, store_id, event_time, observation_time, ingested_at, net_amount, currency, transaction_status) FROM STDIN"
        ) as copy:
            for row in txn_rows:
                copy.write_row(row)
        with cur.copy(
            "COPY data_plane.transaction_authority (transaction_id, source_kind, source_snapshot_id) FROM STDIN"
        ) as copy:
            for row in auth_rows:
                copy.write_row(row)
        with cur.copy(
            "COPY data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, run_id, tenant_id, canonical_table, canonical_id, projected_at) FROM STDIN"
        ) as copy:
            for row in lin_rows:
                copy.write_row(row)

    connection.execute("ANALYZE")
    return {
        "num_tenants": num_tenants,
        "stores_per_tenant": stores_per_tenant,
        "total_stores": total_stores,
        "num_days": num_days,
        "txns_per_store": txns_per_store,
        "cells_per_tenant": cells_per_tenant,
        "txn_day_stride": txn_day_stride,
        "total_txns": len(txn_rows),
        "extra_store_lineage_per_store": extra_store_lineage_per_store,
        "total_lineage_rows": len(lin_rows),
    }


def test_candidate_site_view_eliminates_lateral_rescans_and_matches_legacy_oracle(
    intake_blank_db, record_property,
) -> None:
    spec = MODEL_SPECS["sitescore"]
    start_day = date(2025, 1, 1)
    num_days = 220
    num_tenants = 3
    stores_per_tenant = 20
    txns_per_store = 150
    extra_store_lineage_per_store = 25

    with intake_blank_db.connect() as connection:
        settings = _pin_pg16_benchmark_settings(connection)
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        install_result = ModelReadyViewInstaller(client).install()
        shipped_sha = install_result["sql_sha256"]
        legacy_oracle_sql = _legacy_candidate_site_view_oracle_sql()
        connection.execute(legacy_oracle_sql)

        dataset = _seed_sitescore_benchmark_dataset(
            connection,
            start_day=start_day,
            num_days=num_days,
            num_tenants=num_tenants,
            stores_per_tenant=stores_per_tenant,
            txns_per_store=txns_per_store,
            extra_store_lineage_per_store=extra_store_lineage_per_store,
            include_edge_cases=True,
            candidate_open_offset=110,
        )

        with _fixed_clock(connection) as fixed_clock:
            # 1. Row-by-row, column-by-column exact equality.
            shipped_rows = client.query(
                "SELECT * FROM model_ready.candidate_site_view ORDER BY entity_id"
            )
            legacy_rows = client.query(
                "SELECT * FROM model_ready.candidate_site_view_legacy_oracle ORDER BY entity_id"
            )
            assert len(shipped_rows) == num_tenants * stores_per_tenant
            assert shipped_rows == legacy_rows

            by_store = {row["store_id"]: row for row in shipped_rows}
            assert by_store[_id("store:0:0")]["exclusion_reason"] == "OPENED_ON_MISSING"
            assert by_store[_id("store:0:1")]["exclusion_reason"] == "GEO_IDENTITY_MISSING"
            zero_label = by_store[_id("store:0:2")]
            assert zero_label["realized_90d_net_revenue"] == 0.0
            assert zero_label["label_transaction_count"] == 0
            assert zero_label["is_training_eligible"] is True
            assert by_store[_id("store:0:3")]["exclusion_reason"] == "IDENTITY_LINEAGE_INCOMPLETE"
            assert by_store[_id("store:0:5")]["exclusion_reason"] == "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"
            # High-duplicate store lineage snapshots must remain deduplicated and intact.
            high_dup_row = by_store[_id("store:0:4")]
            assert len(high_dup_row["source_snapshot_ids"]) == len(set(high_dup_row["source_snapshot_ids"]))
            assert str(_id("store-snap-dup:0:4:0")) in high_dup_row["source_snapshot_ids"]
            assert str(_id(f"store-snap-dup:0:4:{extra_store_lineage_per_store - 1}")) in high_dup_row["source_snapshot_ids"]

            # 2. Run official PostgresModelReadySource.inventory AND BoundedModelTrainingRelease.inventory
            #    against BOTH baseline (b0c38536) and shipped views under the exact same settings & 180000ms ceiling.
            legacy_sha = _install_legacy_candidate_site_view(client)
            assert _pin_pg16_benchmark_settings(connection) == settings
            legacy_run = _run_instrumented_inventory(client, spec)
            assert legacy_run["error"] is None
            legacy_inventory = legacy_run["result"]
            assert legacy_inventory is not None
            assert legacy_inventory.installer_sha256 == legacy_sha
            assert legacy_run["inventory_timeout_ms"] == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
            assert [e["phase"] for e in legacy_run["phase_events"]] == [
                "read_contract",
                "stats_sql",
                "read_contract",
            ]
            assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in legacy_run["timeout_settings"]
            legacy_release_run = _run_instrumented_inventory(client, spec, via_release=True)
            assert legacy_release_run["error"] is None
            for key, value in legacy_inventory.to_dict().items():
                assert legacy_release_run["result"][key] == value
            legacy_sql, legacy_params = legacy_run["captured_stats"][0]
            legacy_explained = client.query_one(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + legacy_sql,
                legacy_params,
            )["QUERY PLAN"][0]
            legacy_plan = _summarize_explain_plan(legacy_explained)

            # Restore shipped views & digest via the real installer.
            ModelReadyViewInstaller(client).install()
            assert _pin_pg16_benchmark_settings(connection) == settings
            shipped_run = _run_instrumented_inventory(client, spec)
            assert shipped_run["error"] is None
            shipped_inventory = shipped_run["result"]
            assert shipped_inventory is not None
            assert shipped_inventory.installer_sha256 == shipped_sha
            assert shipped_run["inventory_timeout_ms"] == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
            assert [e["phase"] for e in shipped_run["phase_events"]] == [
                "read_contract",
                "stats_sql",
                "read_contract",
            ]
            assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in shipped_run["timeout_settings"]
            shipped_release_run = _run_instrumented_inventory(client, spec, via_release=True)
            assert shipped_release_run["error"] is None
            for key, value in shipped_inventory.to_dict().items():
                assert shipped_release_run["result"][key] == value
            shipped_sql, shipped_params = shipped_run["captured_stats"][0]
            shipped_explained = client.query_one(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + shipped_sql,
                shipped_params,
            )["QUERY PLAN"][0]
            shipped_plan = _summarize_explain_plan(shipped_explained)

            # 3. Exact inventory denominator & field parity across baseline and shipped.
            legacy_dict = legacy_inventory.to_dict()
            shipped_dict = shipped_inventory.to_dict()
            for key in shipped_dict:
                if key == "installer_sha256":
                    continue
                assert shipped_dict[key] == legacy_dict[key], f"Mismatch on {key}"

            # 4. Assert total CTE scans, coverage rescan elimination, and temp block reduction under pinned work_mem.
            assert legacy_plan["transaction_source_total_scans"] > 2
            assert legacy_plan["transaction_snapshot_source_total_scans"] > 2
            assert legacy_plan["order_day_coverage_total_scans"] > 2

            assert shipped_plan["transaction_snapshot_source_total_scans"] == 0
            assert "transaction_snapshot_source" not in shipped_plan["cte_scans"]
            assert shipped_plan["transaction_source_total_scans"] > 0
            assert all(
                loop == 1 for loop in shipped_plan["cte_scans"]["transaction_source"]["loops"]
            )
            assert shipped_plan["transaction_source_total_scans"] <= 4
            assert (
                shipped_plan["transaction_source_total_scans"]
                < legacy_plan["transaction_source_total_scans"]
            )
            assert shipped_plan["transaction_day_snapshots_total_scans"] > 0
            assert all(
                loop == 1
                for loop in shipped_plan["cte_scans"]["transaction_day_snapshots"]["loops"]
            )
            assert shipped_plan["transaction_day_snapshots_total_scans"] <= 2
            assert (
                shipped_plan["transaction_day_snapshots_total_scans"]
                < legacy_plan["transaction_snapshot_source_total_scans"]
            )
            assert shipped_plan["materialized_order_days_total_scans"] == 1
            assert all(
                loop == 1
                for loop in shipped_plan["cte_scans"]["materialized_order_days"]["loops"]
            )
            assert (
                shipped_plan["order_day_coverage_total_scans"]
                < legacy_plan["order_day_coverage_total_scans"]
            )
            assert shipped_plan["temp_read_blocks"] < legacy_plan["temp_read_blocks"]

            record_property(
                "sitescore_inventory_benchmark",
                json.dumps(
                    {
                        "settings": settings,
                        "fixed_clock": fixed_clock.isoformat(),
                        "dataset": dataset,
                        "legacy": {
                            "installer_sha256": legacy_sha,
                            "total_inventory_ms": legacy_run["total_inventory_ms"],
                            "phase_events": legacy_run["phase_events"],
                            "inventory": legacy_dict,
                            "plan": legacy_plan,
                            "explain": legacy_explained,
                        },
                        "shipped": {
                            "installer_sha256": shipped_sha,
                            "total_inventory_ms": shipped_run["total_inventory_ms"],
                            "phase_events": shipped_run["phase_events"],
                            "inventory": shipped_dict,
                            "plan": shipped_plan,
                            "explain": shipped_explained,
                        },
                    }
                ),
            )


# Each opening puts a DST change inside a window: an exact bound then falls an
# hour (Lord Howe: half an hour) before or after UTC midnight.
DST_CASES = (
    ("UTC", date(2025, 3, 10)),
    ("America/New_York", date(2025, 1, 10)),
    ("America/New_York", date(2025, 3, 10)),
    ("America/New_York", date(2025, 8, 15)),
    ("America/New_York", date(2025, 11, 5)),
    ("Australia/Lord_Howe", date(2025, 4, 7)),
    ("Australia/Lord_Howe", date(2025, 10, 6)),
)


def _session_windows(opened_on: date, zone: ZoneInfo) -> dict[str, datetime]:
    """Window instants as PostgreSQL resolves timestamptz +/- days in ``zone``."""
    cutoff = _at(opened_on, 0).astimezone(zone)

    def shift(days: int) -> datetime:
        # Aware arithmetic keeps the wall clock, exactly like timestamptz + days.
        return (cutoff + timedelta(days=days)).astimezone(UTC)

    return {
        "prior_start": shift(-91),
        "prior_end": shift(-1),
        "label_start": shift(0),
        "label_end": shift(90),
    }


def _seed_dst_boundary_history(
    connection, zone: ZoneInfo, opened_on: date
) -> dict[UUID, dict[str, Any]]:
    """Surround every window bound with events; return the exact expected target rows."""
    daily_runs: dict[date, UUID] = {}
    for offset in range(-93, 93):
        day = opened_on + timedelta(days=offset)
        daily_runs[day] = _insert_run(
            connection,
            name=f"orders:{day.isoformat()}",
            source_kind="orders",
            partition_key=day.isoformat(),
            finished_at=_at(day + timedelta(days=1), 1),
        )

    utc_days = {"prior_start": -91, "prior_end": -1, "label_start": 0, "label_end": 90}
    expected: dict[UUID, dict[str, Any]] = {}
    amount = 0
    for tenant in ("dst-a", "dst-b"):
        # Both tenants use the same cell, so a leak changes counts and lineage.
        windows = _session_windows(opened_on, zone)
        target = f"target-{opened_on}"
        tenant_id, target_id, _ = _insert_store(
            connection, tenant=tenant, store=target, opened_on=opened_on, h3_index=H3_INDEX
        )
        row = expected[target_id] = {
            "tenant_id": str(tenant_id),
            "prior_90d_cell_net_revenue": 0.0,
            "prior_90d_cell_transaction_count": 0,
            "prior_90d_cell_store_count": 0,
            "realized_90d_net_revenue": 0.0,
            "label_transaction_count": 0,
            "source_snapshot_ids": {
                str(_id(f"snapshot:{tenant}:{target}:core.stores")),
                str(_id(f"geography:{tenant}:{target}:initial")),
            },
        }
        for bound, instant in windows.items():
            kind = bound.split("_")[0]
            utc_midnight = _at(opened_on + timedelta(days=utc_days[bound]), 0)
            tick, half_hour = timedelta(microseconds=1), timedelta(minutes=30)
            # "straddle" repeats one snapshot on both sides of the bound, so
            # a deduplicated day group is cut by the window.
            probes = {
                "before": (instant - tick,),
                "equal": (instant,),
                "after": (instant + tick,),
                "utc-before": (utc_midnight - half_hour,),
                "utc-after": (utc_midnight + half_hour,),
                "straddle": (instant - half_hour, instant + half_hour),
            }
            for probe, events in probes.items():
                label = f"{opened_on}:{bound}:{probe}"
                store, store_id = target, target_id
                if kind == "prior":
                    # One store per probe: its own lineage must follow too.
                    store = f"peer-{label}"
                    _, store_id, _ = _insert_store(
                        connection,
                        tenant=tenant,
                        store=store,
                        opened_on=None,
                        h3_index=H3_INDEX,
                    )
                counted = False
                for number, event_time in enumerate(events):
                    amount += 1
                    name = f"{tenant}:{label}:{number}"
                    transaction_id = _insert_transaction(
                        connection,
                        tenant_id=tenant_id,
                        store_id=store_id,
                        name=name,
                        event_time=event_time,
                        amount=amount,
                        daily_runs=daily_runs,
                    )
                    shared = f"{tenant}:{label}:shared"
                    _insert_lineage(
                        connection,
                        name=shared,
                        run_id=daily_runs[event_time.date()],
                        tenant_id=tenant_id,
                        table="core.transactions",
                        entity_id=transaction_id,
                        projected_at=event_time + timedelta(hours=3),
                    )
                    if not windows[f"{kind}_start"] <= event_time < windows[f"{kind}_end"]:
                        continue
                    counted = True
                    revenue, count = (
                        ("prior_90d_cell_net_revenue", "prior_90d_cell_transaction_count")
                        if kind == "prior"
                        else ("realized_90d_net_revenue", "label_transaction_count")
                    )
                    row[revenue] += amount
                    row[count] += 1
                    row["source_snapshot_ids"] |= {
                        str(_id(f"snapshot:{name}")),
                        str(_id(f"snapshot:{shared}")),
                        str(_id(f"geography:{tenant}:{store}:initial")),
                        str(_id(f"snapshot:{tenant}:{store}:core.stores")),
                    }
                if kind == "prior" and counted:
                    row["prior_90d_cell_store_count"] += 1
    connection.execute("ANALYZE")
    return expected


@pytest.mark.parametrize(("zone_name", "opened_on"), DST_CASES)
def test_candidate_site_view_windows_share_exact_instants_across_dst(
    intake_blank_db, zone_name, opened_on, record_property
) -> None:
    """Measures and snapshots use the same instants when a window crosses DST."""
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    spec = MODEL_SPECS["sitescore"]
    zone = ZoneInfo(zone_name)
    if zone_name == "America/New_York":
        assert _session_windows(date(2025, 3, 10), zone)["prior_end"] == _at(date(2025, 3, 9), 1)
        assert _session_windows(date(2025, 8, 15), zone)["label_end"] == _at(date(2025, 11, 13), 1)

    with intake_blank_db.connect() as connection:
        # The deployed session zone comes from the database, not from inventory.
        connection.execute(f"ALTER DATABASE \"{intake_blank_db.dbname}\" SET timezone = '{zone_name}'")
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        expected = _seed_dst_boundary_history(connection, zone, opened_on)

    engine = PostgresEngine(
        intake_blank_db.url(),
        min_pool_size=1,
        max_pool_size=1,
        bootstrap=False,
        validate_schema=False,
    )
    try:
        assert engine.query_one("SELECT current_setting('timezone') AS zone") == {"zone": zone_name}
        ModelReadyViewInstaller(engine).install()
        observed: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
        release = BoundedModelTrainingRelease(
            source=PostgresModelReadySource(engine),
            service=None,  # type: ignore[arg-type]
            artifact_store=None,  # type: ignore[arg-type]
            git_sha="test",
            actor="test",
        )
        # One root transaction keeps CURRENT_TIMESTAMP identical for both versions.
        with engine.transaction():
            clock = engine.query_one("SELECT CURRENT_TIMESTAMP AS clock")
            for version in ("shipped", "legacy"):
                if version == "legacy":
                    _install_legacy_candidate_site_view(engine)
                observed[version] = (
                    engine.query("SELECT * FROM model_ready.candidate_site_view ORDER BY entity_id"),
                    release.inventory(spec),
                )
            assert engine.query_one("SELECT CURRENT_TIMESTAMP AS clock") == clock
    finally:
        engine.close()

    shipped_rows, shipped_inventory = observed["shipped"]
    legacy_rows, legacy_inventory = observed["legacy"]
    targets = {row["store_id"]: row for row in shipped_rows if row["opened_on"] is not None}
    # PostgresEngine returns UUIDs as text and arrays as JSON.
    assert targets.keys() == {str(store_id) for store_id in expected}
    for store_id, want in expected.items():
        got = targets[str(store_id)]
        assert got["is_training_eligible"] is True, got["exclusion_reason"]
        snapshot_ids = json.loads(got["source_snapshot_ids"])
        assert len(snapshot_ids) == len(set(snapshot_ids))
        measured = {**{key: got[key] for key in want}, "source_snapshot_ids": set(snapshot_ids)}
        assert measured == want
    assert shipped_rows == legacy_rows

    assert shipped_inventory.pop("installer_sha256") != legacy_inventory.pop("installer_sha256")
    assert shipped_inventory == legacy_inventory
    assert shipped_inventory["eligible_row_count"] == len(expected)
    assert shipped_inventory["source_snapshot_count"] == len(
        set().union(*(want["source_snapshot_ids"] for want in expected.values()))
    )
    record_property(
        "sitescore_dst_inventory",
        json.dumps(
            {"timezone": zone_name, "opened_on": opened_on, "fixed_clock": clock["clock"], "inventory": shipped_inventory},
            default=str,
        ),
    )


def test_candidate_site_view_empty_sets_match_legacy_oracle(intake_blank_db) -> None:
    spec = MODEL_SPECS["sitescore"]
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        connection.execute(_legacy_candidate_site_view_oracle_sql())
        source = PostgresModelReadySource(client)

        # Case 1: completely empty core.stores.
        assert client.query("SELECT * FROM model_ready.candidate_site_view") == []
        assert client.query("SELECT * FROM model_ready.candidate_site_view_legacy_oracle") == []
        empty_inv = source.inventory(spec)
        assert empty_inv.total_row_count == 0
        assert empty_inv.eligible_row_count == 0
        assert empty_inv.labeled_row_count == 0
        assert not empty_inv.ready

        # Case 2: populated stores with empty transactions and empty order-day proofs.
        connection.execute(
            """
            INSERT INTO core.stores (store_id, tenant_id, store_status, store_format_code, opened_on, source_store_id)
            VALUES
                (%s, %s, 'open', 'express', '2025-04-01', 's-1'),
                (%s, %s, 'open', 'express', NULL, 's-2')
            """,
            (_id("empty:s1"), _id("empty:t1"), _id("empty:s2"), _id("empty:t1")),
        )
        shipped_rows = client.query(
            "SELECT * FROM model_ready.candidate_site_view ORDER BY entity_id"
        )
        legacy_rows = client.query(
            "SELECT * FROM model_ready.candidate_site_view_legacy_oracle ORDER BY entity_id"
        )
        assert len(shipped_rows) == 2
        assert shipped_rows == legacy_rows
        populated_inv = source.inventory(spec)
        assert populated_inv.total_row_count == 2
        assert populated_inv.eligible_row_count == 0
        assert populated_inv.ineligible_row_count == 2
        assert populated_inv.unknown_eligibility_row_count == 0
        assert not populated_inv.ready


# The point-in-time fixture has 181 order days and a store open before all of
# them in the shared cell of each of three tenants. Tenant "a" then moves one
# store on 2025-05-01 08:00, which adds a cell for the 59 days from 2025-05-02.
HEATZONE_POINT_IN_TIME_ROWS = 3 * 181 + 59
HEATZONE_SHARED_CTES = (
    "transaction_source",
    "transaction_segment",
    "cell_segment_sales",
    "cell_segment_snapshots",
    "cell_segment_stores",
    "opened_store_day",
    "cell_origin",
    "cell_facts",
)


def _seed_heatzone_edge_cases(connection, *, start_day: date, num_days: int) -> dict[str, Any]:
    """Cells whose rows differ if a window, weight, tenant or proof is mishandled.

    ``origin`` is a fully covered origin day. Its two tenants share every cell.
    """
    origin = start_day + timedelta(days=91)
    cutoff = _at(origin, 0)
    cells = {name: f"89263064e{index:02x}ffff" for index, name in enumerate(
        ("bounds", "zero", "moved", "unopened", "late", "unproven", "nowhere", "settled", "unsettled")
    )}
    daily_runs = {
        start_day + timedelta(days=offset): _id(
            f"run:order:{(start_day + timedelta(days=offset)).isoformat()}"
        )
        for offset in range(num_days)
    }
    tick = timedelta(microseconds=1)
    for scale, tenant in ((1, "0"), (1000, "1")):
        def sell(store_id, name, event_time, amount, tenant=tenant, scale=scale):
            return _insert_transaction(
                connection,
                tenant_id=_id(f"tenant:{tenant}"),
                store_id=store_id,
                name=f"hz:{tenant}:{name}",
                event_time=event_time,
                amount=amount * scale,
                daily_runs=daily_runs,
            )

        def open_store(name, cell, opened_on, tenant=tenant):
            return _insert_store(
                connection, tenant=tenant, store=f"hz-{name}", opened_on=opened_on,
                h3_index=cells[cell],
            )[1]

        early = start_day - timedelta(days=30)
        # Both sides of every half-open bound, a refund and a zero amount.
        bounds = open_store("bounds", "bounds", early)
        for number, days in enumerate((-91, -29, -1, 0, 28)):
            instant = cutoff + timedelta(days=days)
            for side, event_time in (("before", instant - tick), ("at", instant)):
                if event_time >= _at(start_day, 0):
                    sell(bounds, f"{days}:{side}", event_time, 2 ** number + 0.25)
        sell(bounds, "refund", cutoff - timedelta(days=40), -3.5)
        sell(bounds, "free", cutoff + timedelta(days=3), 0.0)
        # One snapshot projected two orders; it must be listed once.
        for number in range(2):
            order = sell(bounds, f"twin:{number}", cutoff - timedelta(days=10, hours=number), 7.0)
            _insert_lineage(
                connection, name=f"hz:{tenant}:twin", run_id=daily_runs[origin - timedelta(days=10)],
                tenant_id=_id(f"tenant:{tenant}"), table="core.transactions", entity_id=order,
                projected_at=cutoff,
            )
        # Prior sales and no later sale: the label is a legitimate zero.
        sell(open_store("zero", "zero", early), "zero", cutoff - timedelta(days=5), 11.0)
        # Unequal store lineage weighs the cell average; one store then moves away.
        moved = open_store("moved", "moved", early)
        neighbour = open_store("neighbour", "moved", origin - timedelta(days=3))
        for number in range(3):
            _insert_lineage(
                connection, name=f"hz:{tenant}:moved:{number}",
                run_id=_id(f"run:identity:{tenant}:hz-moved"), tenant_id=_id(f"tenant:{tenant}"),
                table="core.stores", entity_id=moved, projected_at=_at(date(2024, 1, 2), number),
            )
        connection.execute(
            "UPDATE data_plane.place_geography SET latitude = 25.0123457, longitude = 121.5000001, "
            "geocode_confidence = 0.3333, city = 'Keelung' WHERE store_id = %s",
            (neighbour,),
        )
        _insert_geography(
            connection, tenant_id=_id(f"tenant:{tenant}"), store_id=moved, name=f"hz:{tenant}:move",
            run_id=_id(f"run:identity:{tenant}:hz-moved"), h3_index=cells["zero"],
            valid_from=cutoff + timedelta(hours=6), observed_at=cutoff + timedelta(hours=7),
        )
        for days in (-20, -2, 0, 1, 12):
            sell(moved, f"moved:{days}", cutoff + timedelta(days=days, hours=5, minutes=59), 13.0)
            sell(moved, f"moved:{days}:later", cutoff + timedelta(days=days, hours=6), 17.0)
        # A store that never opened still sells in, and lends lineage to, the cell.
        open_store("opened-peer", "unopened", early)
        sell(open_store("unopened", "unopened", None), "unopened", cutoff - timedelta(days=7), 19.0)
        # Observed at the source only after the cutoff.
        late = sell(open_store("late", "late", early), "late", cutoff - timedelta(days=4), 23.0)
        connection.execute(
            "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
            "WHERE transaction_id = %s",
            (cutoff + timedelta(hours=1), cutoff + timedelta(hours=2), late),
        )
        # Its store lineage is gone, so neither identity nor sales are proven.
        unproven = open_store("unproven", "unproven", early)
        sell(unproven, "unproven", cutoff - timedelta(days=6), 29.0)
        connection.execute(
            "DELETE FROM data_plane.canonical_lineage "
            "WHERE canonical_table = 'core.stores' AND canonical_id = %s",
            (unproven,),
        )
        # A cell without coordinates keeps its own exclusion reason.
        nowhere = open_store("nowhere", "nowhere", early)
        connection.execute(
            "UPDATE data_plane.place_geography SET latitude = NULL, longitude = NULL, "
            "geocode_confidence = NULL WHERE store_id = %s",
            (nowhere,),
        )
        # Store lineage written by an order run that never succeeded proves the
        # store's sales only once that run is settled.
        for name in ("settled", "unsettled"):
            open_store(f"{name}-peer", name, early)
            seller = open_store(name, name, None)
            sell(seller, name, cutoff - timedelta(days=8), 31.0)
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET run_id = %s, source_kind = 'orders' "
                "WHERE canonical_table = 'core.stores' AND canonical_id = %s",
                (_id(f"run:hz-{name}"), seller),
            )
    for name, day in (("settled", start_day + timedelta(days=3)), ("unsettled", date(2099, 3, 1))):
        _insert_run(
            connection, name=f"hz-{name}", source_kind="orders", partition_key=day.isoformat(),
            status="RUNNING", started_at=_at(day - timedelta(days=3), 0), finished_at=None,
            reconciled=False, partition_complete=False,
        )
    connection.execute(
        """
        INSERT INTO model_ready.order_run_settlement_approvals (
            run_id, completion_run_id, run_status, run_processed_count, run_finished_at,
            completion_finished_at, reread_snapshot_ids, reason, evidence_ref,
            approved_by, approved_at, recorded_by
        )
        SELECT chunk.run_id, reread.run_id, chunk.status, chunk.processed_count, NULL,
               reread.finished_at,
               owned.ids || ARRAY(
                   SELECT gen_random_uuid()
                   FROM generate_series(1, reread.processed_count - cardinality(owned.ids))
               ),
               'SIMULATED', 'SIMULATED', 'approver', now() - interval '1 minute', 'operator'
        FROM data_plane.ingestion_runs AS chunk
        CROSS JOIN data_plane.ingestion_runs AS reread
        CROSS JOIN LATERAL (
            SELECT array_agg(source_snapshot_id) AS ids
            FROM data_plane.canonical_lineage WHERE run_id = chunk.run_id
        ) AS owned
        WHERE chunk.run_id = %s AND reread.run_id = %s
        """,
        (_id("run:hz-settled"), daily_runs[start_day + timedelta(days=3)]),
    )
    # The reread replaced what the stopped run had projected before it began.
    connection.execute(
        "UPDATE data_plane.canonical_lineage SET projected_at = %s WHERE run_id = %s",
        (_at(start_day, 0), _id("run:hz-settled")),
    )
    connection.execute("ANALYZE")
    return {"origin": origin, "cells": cells}


def test_heatzone_training_view_matches_legacy_oracle_and_shares_every_scan(
    intake_blank_db, record_property
) -> None:
    spec = MODEL_SPECS["heatzone"]
    start_day, num_days = date(2025, 1, 1), 150
    missing_day = start_day + timedelta(days=125)

    with intake_blank_db.connect() as connection:
        settings = _pin_pg16_benchmark_settings(connection)
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        shipped_sha = ModelReadyViewInstaller(client).install()["sql_sha256"]
        connection.execute(_legacy_heatzone_training_view_oracle_sql())
        dataset = _seed_sitescore_benchmark_dataset(
            connection,
            start_day=start_day,
            num_days=num_days,
            num_tenants=2,
            stores_per_tenant=12,
            txns_per_store=40,
            extra_store_lineage_per_store=4,
            include_edge_cases=False,
            candidate_open_offset=95,
            cells_per_tenant=4,
            txn_day_stride=7,
        )
        edges = _seed_heatzone_edge_cases(connection, start_day=start_day, num_days=num_days)
        # Its orders stay; only the proof that the day was read completely goes.
        connection.execute(
            "UPDATE data_plane.ingestion_runs SET partition_complete = FALSE WHERE run_id = %s",
            (_id(f"run:order:{missing_day.isoformat()}"),),
        )

        with _fixed_clock(connection) as fixed_clock:
            shipped_rows = client.query(
                "SELECT * FROM model_ready.heatzone_training_view ORDER BY entity_id"
            )
            legacy_rows = client.query(
                "SELECT * FROM model_ready.heatzone_training_view_legacy_oracle ORDER BY entity_id"
            )
            assert shipped_rows
            assert shipped_rows == legacy_rows
            by_key = {
                (row["tenant_id"], row["h3_index"], row["origin_date"]): row for row in shipped_rows
            }
            assert len(by_key) == len(shipped_rows)
            assert missing_day not in {row["origin_date"] for row in shipped_rows}
            assert {row["exclusion_reason"] for row in shipped_rows} >= {
                None,
                "GEO_IDENTITY_MISSING",
                "IDENTITY_LINEAGE_NOT_POINT_IN_TIME",
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
                "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME",
                "LABEL_28D_PARTITION_COVERAGE_INCOMPLETE",
            }

            def at_origin(cell: str, tenant: str = "0") -> dict[str, Any]:
                return by_key[_id(f"tenant:{tenant}"), edges["cells"][cell], edges["origin"]]

            for tenant, scale in (("0", 1), ("1", 1000)):
                bounds = at_origin("bounds", tenant)
                assert bounds["is_training_eligible"] is True
                # at -91 | before/at -29 | before -1, plus the refund and the twins.
                assert bounds["prior_90d_cell_net_revenue"] == pytest.approx(
                    (1.25 + 2.25 * 2 + 4.25 - 3.5 + 14.0) * scale
                )
                assert bounds["prior_90d_transaction_count"] == 7
                assert bounds["prior_28d_cell_net_revenue"] == pytest.approx(
                    (2.25 + 4.25 + 14.0) * scale
                )
                assert bounds["prior_28d_transaction_count"] == 4
                # at 0 | before +28, plus the free order.
                assert bounds["realized_28d_cell_net_revenue"] == pytest.approx(
                    (8.25 + 16.25) * scale
                )
                assert bounds["label_transaction_count"] == 3
                snapshots = bounds["source_snapshot_ids"]
                assert len(snapshots) == len(set(snapshots))
                assert str(_id(f"snapshot:hz:{tenant}:twin")) in snapshots
                assert str(_id(f"snapshot:hz:{tenant}:-91:at")) in snapshots
                # Sold in the one-day gap between the prior and label windows.
                assert str(_id(f"snapshot:hz:{tenant}:-1:at")) not in snapshots
                assert str(_id(f"snapshot:hz:{tenant}:28:at")) not in snapshots
            zero = at_origin("zero")
            assert zero["is_training_eligible"] is True
            # The moved store sells here from cutoff + 6 h: only its later order on
            # day 0, then both of its orders on days 1 and 12.
            assert zero["realized_28d_cell_net_revenue"] == 17.0 + (13.0 + 17.0) * 2
            assert zero["label_transaction_count"] == 5
            settled = by_key[
                _id("tenant:0"), edges["cells"]["unopened"], edges["origin"]
            ]
            assert settled["is_training_eligible"] is True
            assert settled["realized_28d_cell_net_revenue"] == 0.0
            assert settled["label_transaction_count"] == 0
            assert str(_id("snapshot:0:hz-unopened:core.stores")) in settled["source_snapshot_ids"]
            assert at_origin("late")["exclusion_reason"] == "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"
            assert at_origin("unproven")["exclusion_reason"] == "IDENTITY_LINEAGE_NOT_POINT_IN_TIME"
            nowhere = at_origin("nowhere")
            assert nowhere["exclusion_reason"] == "GEO_IDENTITY_MISSING"
            assert nowhere["confidence"] is None
            for tenant in ("0", "1"):
                assert at_origin("settled", tenant)["is_training_eligible"] is True
                assert (
                    at_origin("unsettled", tenant)["exclusion_reason"]
                    == "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME"
                )

            runs: dict[str, dict[str, Any]] = {}
            for version in ("legacy", "shipped"):
                if version == "legacy":
                    digest = _install_legacy_heatzone_training_view(client)
                else:
                    assert ModelReadyViewInstaller(client).install()["sql_sha256"] == shipped_sha
                    digest = shipped_sha
                assert _pin_pg16_benchmark_settings(connection) == settings
                run = _run_instrumented_inventory(client, spec)
                release_run = _run_instrumented_inventory(client, spec, via_release=True)
                assert run["error"] is None and release_run["error"] is None
                assert run["timeout_settings"][0] == str(INVENTORY_STATEMENT_TIMEOUT_MS)
                assert [event["phase"] for event in run["phase_events"]] == [
                    "read_contract",
                    "stats_sql",
                    "read_contract",
                ]
                inventory = run["result"].to_dict()
                assert inventory["installer_sha256"] == digest
                assert {key: release_run["result"][key] for key in inventory} == inventory
                stats_sql, params = run["captured_stats"][0]
                explained = client.query_one(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + stats_sql, params
                )["QUERY PLAN"][0]
                runs[version] = {
                    "inventory": inventory,
                    "total_inventory_ms": run["total_inventory_ms"],
                    "plan": _summarize_explain_plan(explained),
                    "explain": explained,
                }

        legacy, shipped = runs["legacy"], runs["shipped"]
        assert {**legacy["inventory"], "installer_sha256": shipped_sha} == shipped["inventory"]
        assert shipped["inventory"]["total_row_count"] == len(shipped_rows)
        assert shipped["inventory"]["eligible_row_count"] == sum(
            row["is_training_eligible"] for row in shipped_rows
        )

        # The old plan rescans per cell-day; the new one reads each set once per use.
        assert legacy["plan"]["transaction_source_total_scans"] > len(shipped_rows)
        assert legacy["plan"]["order_day_coverage_total_scans"] > len(shipped_rows)
        _assert_heatzone_sets_are_shared(shipped["explain"])
        record_property(
            "heatzone_inventory_benchmark",
            json.dumps(
                {
                    "settings": settings,
                    "fixed_clock": fixed_clock.isoformat(),
                    "dataset": dataset,
                    **runs,
                }
            ),
        )


def _assert_heatzone_sets_are_shared(explained: dict[str, Any]) -> None:
    """No shared set is rescanned per cell-day and no set of cell-days is looped over."""
    scans = _summarize_explain_plan(explained)["cte_scans"]
    assert "transaction_snapshot_source" not in scans
    for name in HEATZONE_SHARED_CTES:
        assert set(scans[name]["loops"]) == {1}, name
    full_joins = [
        node["Node Type"]
        for node in _walk_plan(explained["Plan"])
        if node.get("Join Type") == "Full"
    ]
    assert len(full_joins) == 2
    assert set(full_joins) <= {"Hash Join", "Merge Join"}


def test_order_day_proofs_scan_rereads_only_for_runs_a_reread_covers(intake_blank_db) -> None:
    """Pairs of runs whose bounds do not match must not scan the reread chain.

    Every geographic and forecast inventory reads these proofs, HeatZone three
    times, so a scan per pair of runs grew with the cube of the run count.
    """
    first_day, num_days, num_legacy = date(2025, 1, 1), 80, 30
    with intake_blank_db.connect() as connection:
        _pin_pg16_benchmark_settings(connection)
        _install_minimal_authoritative_schema(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        for offset in range(num_days):
            day = first_day + timedelta(days=offset)
            # Runs without recorded bounds, each settled by the later daily read.
            if offset < num_legacy:
                _insert_run(
                    connection, name=f"legacy:{day}", source_kind="orders",
                    partition_key=day.isoformat(), legacy_window=True,
                    finished_at=_at(day + timedelta(days=1), 0),
                )
            _insert_run(
                connection, name=f"daily:{day}", source_kind="orders",
                partition_key=day.isoformat(), finished_at=_at(day + timedelta(days=1), 2),
            )
        connection.execute("ANALYZE")
        explained = client.query_one(
            "EXPLAIN (ANALYZE, FORMAT JSON) SELECT * FROM model_ready.geographic_order_utc_days"
        )["QUERY PLAN"][0]
        assert explained["Plan"]["Actual Rows"] == num_days
        settled = connection.execute(
            "SELECT count(DISTINCT run_id) FROM model_ready.order_run_settlements"
        ).fetchone()[0]
        assert settled == num_days + num_legacy
        # The day proofs read the settlements twice.
        scans = _summarize_explain_plan(explained)["cte_scans"]["reread"]["total_scans"]
        assert 2 * num_legacy <= scans <= 2 * 2 * (num_days + num_legacy)


HEATZONE_DST_CASES = (
    ("UTC", date(2025, 3, 10)),
    ("America/New_York", date(2025, 3, 10)),
    ("America/New_York", date(2025, 11, 3)),
    ("Australia/Lord_Howe", date(2025, 4, 7)),
    ("Australia/Lord_Howe", date(2025, 10, 6)),
)


@pytest.mark.parametrize(("zone_name", "origin_day"), HEATZONE_DST_CASES)
def test_heatzone_training_view_windows_share_exact_instants_across_dst(
    intake_blank_db, zone_name, origin_day
) -> None:
    """Every origin's amounts, counts and snapshots use the session zone's instants."""
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    zone = ZoneInfo(zone_name)

    def windows(day: date) -> dict[str, datetime]:
        cutoff = _at(day, 0).astimezone(zone)
        # Aware arithmetic keeps the wall clock, exactly like timestamptz + days.
        return {
            name: (cutoff + timedelta(days=days)).astimezone(UTC)
            for name, days in (
                ("prior_90d", -91), ("prior_28d", -29), ("prior_end", -1), ("label", 0), ("label_end", 28)
            )
        }

    first_day = origin_day - timedelta(days=95)
    days = [first_day + timedelta(days=offset) for offset in range(127)]
    tick, half_hour = timedelta(microseconds=1), timedelta(minutes=30)
    with intake_blank_db.connect() as connection:
        connection.execute(f"ALTER DATABASE \"{intake_blank_db.dbname}\" SET timezone = '{zone_name}'")
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        daily_runs = {
            day: _insert_run(
                connection,
                name=f"orders:{day.isoformat()}",
                source_kind="orders",
                partition_key=day.isoformat(),
                finished_at=_at(day + timedelta(days=1), 1),
            )
            for day in days
        }
        # (event time, amount, snapshot) per tenant; both tenants share one cell.
        sales: dict[str, list[tuple[datetime, int, str]]] = {}
        for tenant in ("dst-a", "dst-b"):
            tenant_id, store_id, _ = _insert_store(
                connection, tenant=tenant, store="only", opened_on=date(2024, 6, 1)
            )
            instants = set()
            for name, instant in windows(origin_day).items():
                offset = {"prior_90d": -91, "prior_28d": -29, "prior_end": -1, "label": 0, "label_end": 28}
                midnight = _at(origin_day + timedelta(days=offset[name]), 0)
                instants |= {instant - tick, instant, instant + tick}
                instants |= {instant - half_hour, instant + half_hour}
                instants |= {midnight - half_hour, midnight + half_hour}
            for number, event_time in enumerate(sorted(instants), start=1):
                amount = number * (1 if tenant == "dst-a" else 1000)
                _insert_transaction(
                    connection,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    name=f"{tenant}:{number}",
                    event_time=event_time,
                    amount=amount,
                    daily_runs=daily_runs,
                )
                sales.setdefault(str(tenant_id), []).append(
                    (event_time, amount, str(_id(f"snapshot:{tenant}:{number}")))
                )
        connection.execute("ANALYZE")

    engine = PostgresEngine(
        intake_blank_db.url(), min_pool_size=1, max_pool_size=1, bootstrap=False, validate_schema=False
    )
    try:
        assert engine.query_one("SELECT current_setting('timezone') AS zone") == {"zone": zone_name}
        ModelReadyViewInstaller(engine).install()
        spec = MODEL_SPECS["heatzone"]
        observed = {}
        with engine.transaction():
            for version in ("shipped", "legacy"):
                if version == "legacy":
                    _install_legacy_heatzone_training_view(engine)
                observed[version] = (
                    engine.query(
                        "SELECT * FROM model_ready.heatzone_training_view ORDER BY entity_id"
                    ),
                    PostgresModelReadySource(engine).inventory(spec).to_dict(),
                )
    finally:
        engine.close()

    shipped_rows, shipped_inventory = observed["shipped"]
    legacy_rows, legacy_inventory = observed["legacy"]
    assert len(shipped_rows) == 2 * len(days)
    for row in shipped_rows:
        bound = windows(date.fromisoformat(str(row["origin_date"])))
        events = sales[str(row["tenant_id"])]

        def between(start: str, end: str, bound=bound, events=events):
            return [event for event in events if bound[start] <= event[0] < bound[end]]

        prior, recent, label = (
            between("prior_90d", "prior_end"),
            between("prior_28d", "prior_end"),
            between("label", "label_end"),
        )
        assert (
            row["prior_90d_cell_net_revenue"],
            row["prior_90d_transaction_count"],
            row["prior_90d_transaction_days"],
            row["prior_28d_cell_net_revenue"],
            row["prior_28d_transaction_count"],
            row["realized_28d_cell_net_revenue"],
            row["label_transaction_count"],
        ) == (
            sum(event[1] for event in prior),
            len(prior),
            len({event[0].date() for event in prior}),
            sum(event[1] for event in recent),
            len(recent),
            sum(event[1] for event in label),
            len(label),
        ), row["entity_id"]
        listed = json.loads(row["source_snapshot_ids"])
        assert len(listed) == len(set(listed)) == 2 + len(prior) + len(label)
        assert {event[2] for event in prior + label} <= set(listed)
    assert shipped_rows == legacy_rows
    assert shipped_inventory.pop("installer_sha256") != legacy_inventory.pop("installer_sha256")
    assert shipped_inventory == legacy_inventory
    assert shipped_inventory["eligible_row_count"] > 0


def test_heatzone_training_view_empty_sets_match_legacy_oracle(intake_blank_db) -> None:
    spec = MODEL_SPECS["heatzone"]
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        connection.execute(_legacy_heatzone_training_view_oracle_sql())
        source = PostgresModelReadySource(client)

        def both() -> list[dict[str, Any]]:
            shipped, legacy = (
                client.query(f"SELECT * FROM model_ready.{view} ORDER BY entity_id")
                for view in ("heatzone_training_view", "heatzone_training_view_legacy_oracle")
            )
            assert shipped == legacy
            return shipped

        def counts() -> tuple[int | None, ...]:
            inventory = source.inventory(spec)
            assert not inventory.ready
            return (
                inventory.total_row_count,
                inventory.eligible_row_count,
                inventory.ineligible_row_count,
                inventory.unknown_eligibility_row_count,
            )

        # Nothing at all, then stores without a single proven order day.
        assert both() == []
        assert counts() == (0, 0, 0, 0)
        tenant_id, store_id, _ = _insert_store(
            connection, tenant="empty", store="open", opened_on=date(2025, 1, 1)
        )
        _insert_store(connection, tenant="empty", store="unopened", opened_on=None)
        assert both() == []
        assert counts() == (0, 0, 0, 0)

        # Proven days without orders are rows with measured zeros, not missing rows.
        daily_runs = {
            day: _insert_run(
                connection,
                name=f"orders:{day.isoformat()}",
                source_kind="orders",
                partition_key=day.isoformat(),
                finished_at=_at(day + timedelta(days=1), 1),
            )
            for day in (date(2025, 4, 1), date(2025, 4, 2))
        }
        rows = both()
        assert len(rows) == 2
        for row in rows:
            assert row["realized_28d_cell_net_revenue"] == 0.0
            assert row["label_transaction_count"] == row["prior_90d_transaction_count"] == 0
            assert row["feature_transaction_available_at"] is None
            assert row["exclusion_reason"] == "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"
        assert counts()[:2] == (2, 0)

        # A single order whose windows cover nothing else.
        _insert_transaction(
            connection,
            tenant_id=tenant_id,
            store_id=store_id,
            name="empty-only",
            event_time=_at(date(2025, 4, 1), 0),
            amount=5.0,
            daily_runs=daily_runs,
        )
        assert [row["realized_28d_cell_net_revenue"] for row in both()] == [5.0, 0.0]


@pytest.mark.parametrize(
    ("model_key", "expected_rows"), (("sitescore", 6), ("heatzone", HEATZONE_POINT_IN_TIME_ROWS))
)
def test_geo_view_inventory_timeout_fails_closed_without_zeroing_counts(
    intake_blank_db, model_key, expected_rows
) -> None:
    assert INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
    spec = MODEL_SPECS[model_key]
    view = spec.relation.removeprefix("model_ready.")
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        _seed_point_in_time_history(connection)
        connection.execute("ANALYZE")

        # Confirm the view and official inventory are non-empty before injecting cancellation.
        row_count = connection.execute(
            f"SELECT count(*) FROM {spec.relation}"
        ).fetchone()[0]
        assert row_count == expected_rows
        normal_source = PostgresModelReadySource(client)
        assert normal_source.inventory_timeout_ms == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
        baseline_inv = normal_source.inventory(spec)
        assert baseline_inv.total_row_count == expected_rows
        assert baseline_inv.eligible_row_count > 0

        # Replace the view body with a row-dependent sleep under the same column contract
        # so PostgreSQL scans non-empty candidate rows before statement_timeout cancels stats SQL.
        cols = [
            row["column_name"]
            for row in client.query(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'model_ready' AND table_name = ? "
                "ORDER BY ordinal_position",
                (view,),
            )
        ]
        connection.execute(f"ALTER VIEW {spec.relation} RENAME TO {view}_real")
        connection.execute(
            f"CREATE VIEW {spec.relation} AS "
            f"SELECT {', '.join(cols)} FROM {spec.relation}_real "
            f"WHERE CASE WHEN entity_id IS NOT NULL THEN pg_sleep(0.25) IS NOT NULL ELSE FALSE END"
        )
        # Re-read contract after rename/create so cancellation happens strictly inside stats SQL.
        for via_release in (True, False):
            run = _run_instrumented_inventory(
                client, spec, timeout_ms=25, via_release=via_release
            )
            assert run["result"] is None
            assert isinstance(run["error"], ModelReadyDataError)
            message = str(run["error"])
            assert "MODEL_READY_INVENTORY_TIMEOUT" in message
            assert "ceiling 25 ms" in message
            assert "no counts are known" in message
            assert [e["phase"] for e in run["phase_events"]] == [
                "read_contract",
                "stats_sql_error",
            ]
            assert run["phase_events"][1]["sqlstate"] == "57014"
            assert run["timeout_settings"] == ["25", "0", "25"]

        # A stricter caller limit wins over the 180000 ms ceiling and still refuses.
        connection.execute("SET statement_timeout = '40ms'")
        run = _run_instrumented_inventory(client, spec, via_release=True)
        assert run["result"] is None
        assert isinstance(run["error"], ModelReadyDataError)
        assert "no counts are known" in str(run["error"])
        assert run["phase_events"][-1]["phase"] == "stats_sql_error"
        assert run["phase_events"][-1]["sqlstate"] == "57014"
        assert run["timeout_settings"] == ["40", "40", "40"]


def _release_inventory(database, model_key: str, monkeypatch, capsys) -> tuple[dict[str, Any], str]:
    """The operator's own command over the production engine, on the scratch database."""
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    for name, value in {
        # Accepted by the settings but never opened: the engine below has its own pool.
        "ODAY_DATABASE_URL": "postgresql://runtime-user@10.20.30.40:5432/oday_models",
        "MLFLOW_TRACKING_URI": "https://mlflow.simulated.internal",
        "ODP_MODEL_ARTIFACT_ROOT": "gs://oday-simulated-models/releases",
        "ODP_RELEASE_COMMIT_SHA": "0123456789abcdef",
        "ODP_MODEL_TRAINING_ACTOR": "simulated-operator",
    }.items():
        monkeypatch.setenv(name, value)
    engine = PostgresEngine(
        "postgresql://isolated@127.0.0.1/isolated",
        pool=ConnectionPool(
            make_conninfo(**{**database.server.admin_params, "dbname": database.dbname}),
            min_size=1, max_size=1, kwargs={"row_factory": dict_row}, open=True,
        ),
        bootstrap=False, validate_schema=False,
    )
    application = BoundedModelTrainingRelease(
        source=PostgresModelReadySource(engine),
        service=None,  # type: ignore[arg-type]
        artifact_store=None,  # type: ignore[arg-type]
        git_sha="0123456789abcdef",
        actor="simulated-operator",
    )
    capsys.readouterr()
    code = release_main(
        ["inventory", "--model", model_key],
        resource_builder=lambda _settings: ProductionResources(engine, application),
    )
    printed, errors = capsys.readouterr()
    assert not errors
    (item,) = json.loads(printed)["models"]
    assert code == (0 if item["trainable"] else 2)
    return item, printed


@pytest.mark.parametrize("model_key", ("sitescore", "heatzone"))
def test_release_inventory_command_explains_why_geo_rows_are_excluded(
    intake_blank_db, monkeypatch, capsys, model_key
) -> None:
    spec = MODEL_SPECS[model_key]
    private = "account-owner@example.invalid"
    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        ModelReadyViewInstaller(_PsycopgInstallationClient(connection)).install()

        def read() -> tuple[dict[str, Any], str]:
            item, printed = _release_inventory(intake_blank_db, model_key, monkeypatch, capsys)
            # An independent read of the same view, never a second product query.
            by_reason = dict(
                connection.execute(
                    f"SELECT exclusion_reason, count(*) FROM {spec.relation} "
                    "WHERE is_training_eligible IS NOT TRUE GROUP BY exclusion_reason"
                ).fetchall()
            )
            if None in by_reason:
                by_reason["REASON_NOT_STATED"] = by_reason.pop(None)
            assert item["exclusion_reason_counts"] == by_reason
            assert sum(by_reason.values()) == (
                item["ineligible_row_count"] + item["unknown_eligibility_row_count"]
            )
            return item, printed

        # Counted, and nothing was there to exclude.
        empty, _ = read()
        assert empty["total_row_count"] == 0
        assert empty["exclusion_reason_counts"] == {}
        assert empty["measurement_status"] == "COMPLETE" and empty["ready"] is False

        tenant_a, target_a, _, _, _ = _seed_point_in_time_history(connection)
        if model_key == "sitescore":
            _insert_store(connection, tenant="a", store="unopened", opened_on=None)
            # Too early for 90 proven days before it; too late for 90 after it.
            for store, days in (("early", -10), ("late", 30)):
                _insert_store(
                    connection, tenant="b", store=store, opened_on=ORIGIN + timedelta(days=days)
                )
            # A label order that the source only observes in the future.
            label = _id("transaction:a-label")
            future = datetime(2999, 1, 1, tzinfo=UTC)
            connection.execute(
                "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                "WHERE transaction_id = %s", (future, future, label),
            )
            connection.execute(
                "UPDATE data_plane.canonical_lineage SET projected_at = %s "
                "WHERE canonical_id = %s", (future, label),
            )
        else:
            # On the next origin the target store's place begins at the cutoff itself.
            connection.execute(
                "UPDATE data_plane.place_geography SET valid_from = %s WHERE store_id = %s",
                (_at(ORIGIN + timedelta(days=1), 0), target_a),
            )
        # Names a person could recognize, in every free-text column the views read.
        connection.execute(
            "UPDATE data_plane.place_geography SET city = %s, district = %s", (private, private)
        )
        connection.execute("UPDATE core.stores SET store_format_code = %s", (private,))

        item, printed = read()
        counts = item["exclusion_reason_counts"]
        if model_key == "sitescore":
            assert counts == {
                # The three oldest stores opened hours before their first known place.
                "GEO_IDENTITY_MISSING": 3,
                "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE": 1,
                "LABEL_NOT_MATURE": 1,
                "OPENED_ON_MISSING": 1,
                "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE": 1,
            }
        else:
            assert counts["IDENTITY_LINEAGE_NOT_POINT_IN_TIME"] == 1
            assert counts["PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE"] > 0
            assert counts["LABEL_28D_PARTITION_COVERAGE_INCOMPLETE"] > 0
        assert item["eligible_row_count"] > 0
        assert item["measurement_status"] == "COMPLETE" and item["ready"] is True
        rows = connection.execute(
            f"SELECT DISTINCT tenant_id::text, entity_id FROM {spec.relation}"
        ).fetchall()
        identities = {part for row in rows for part in row}
        identities |= {
            str(value) for row in connection.execute("SELECT store_id FROM core.stores").fetchall()
            for value in row
        }
        assert str(tenant_a) in identities and str(target_a) in identities
        assert private not in printed
        assert not [value for value in identities if value in printed]
