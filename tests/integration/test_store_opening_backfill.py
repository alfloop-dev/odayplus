"""Integration tests for authoritative store opening date binding & backfill engine (ODP-STORE-OPENING-001).

Proves:
- Approved source identity and snapshot lineage are persisted.
- opened_on is never inferred from created_at or ingestion_time.
- Backfill is tenant-safe and idempotent.
- Eligible stores with missing authority fail closed.
- PostgreSQL / DB integration proves replay and conflict behavior.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import pytest

from apps.data_platform.store_opening import (
    MissingStoreOpeningAuthorityError,
    StoreOpeningBackfillEngine,
    TenantIsolationError,
    UnauthoritativeStoreOpeningError,
    validate_store_opening_record,
)
from modules.external_data.connectors.store_opening import (
    StoreOpeningAuthorityConnector,
)
from product_ops.modeling.store_opening_backfill import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_SCHEMA_SQL = (
    REPO_ROOT / "apps" / "data_platform" / "sql" / "control_schema.sql"
).read_text(encoding="utf-8")
LINEAGE_SQL_PATH = (
    REPO_ROOT / "infra" / "db" / "migrations" / "000010_store_opening_authority_lineage.sql"
)


@pytest.fixture
def test_db_conn():
    """Create in-memory SQLite database initialized with stores, ingestion_runs, canonical_lineage, and store_opening_authority_lineage tables."""
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE stores (
            store_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            store_name TEXT NOT NULL,
            opened_on DATE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE ingestion_runs (
            run_id TEXT PRIMARY KEY,
            source_database TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            partition_key TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE canonical_lineage (
            source_snapshot_id TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            source_id TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            run_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            canonical_table TEXT NOT NULL,
            canonical_id TEXT NOT NULL,
            projected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source_snapshot_id, canonical_table, canonical_id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE store_opening_authority_lineage (
            lineage_id TEXT PRIMARY KEY,
            source_snapshot_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            store_id TEXT NOT NULL,
            opened_on DATE NOT NULL,
            authority_type TEXT NOT NULL,
            provenance_note TEXT,
            content_sha256 TEXT NOT NULL,
            projected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (source_snapshot_id, store_id)
        )
        """
    )
    conn.commit()
    yield conn
    conn.close()


def test_validate_record_accepts_approved_authority():
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    record = {
        "source_id": "SRC-AUTH-STORE-OPENING",
        "snapshot_id": str(snapshot_id),
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": "2026-05-15",
        "authority_type": "AUDITED_MERCHANT_RECORD",
        "provenance_note": "Signed grand opening certificate",
    }
    auth = validate_store_opening_record(record)
    assert auth.opened_on == date(2026, 5, 15)
    assert auth.source_id == "SRC-AUTH-STORE-OPENING"
    assert auth.created_at_ignored is True


def test_validate_record_fails_closed_when_inferred_from_created_at():
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    # Case 1: Inferred flag set to True
    rec1 = {
        "source_id": "SRC-AUTH-STORE-OPENING",
        "snapshot_id": str(snapshot_id),
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": "2026-05-15",
        "inferred_from_created_at": True,
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="never be inferred from created_at"):
        validate_store_opening_record(rec1)

    # Case 2: opened_on matches raw created_at timestamp string
    rec2 = {
        "source_id": "SRC-AUTH-STORE-OPENING",
        "snapshot_id": str(snapshot_id),
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": "2026-05-15T08:00:00Z",
        "created_at": "2026-05-15T08:00:00Z",
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="matches raw created_at timestamp"):
        validate_store_opening_record(rec2)


def test_validate_record_rejects_unapproved_source():
    record = {
        "source_id": "SRC-UNKNOWN-GUESSED-SOURCE",
        "snapshot_id": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        "store_id": str(uuid.uuid4()),
        "opened_on": "2026-05-15",
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Unapproved source identity"):
        validate_store_opening_record(record)


def test_backfill_engine_persists_opened_on_and_lineage(test_db_conn):
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    cur = test_db_conn.cursor()
    cur.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name, opened_on) VALUES (?, ?, ?, NULL)",
        (str(store_id), str(tenant_id), "Test Store Alpha"),
    )
    test_db_conn.commit()

    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn, schema="data_plane")
    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store_id),
            "opened_on": "2026-06-01",
            "authority_type": "APPROVED_GOVERNMENT_REGISTRY",
        }
    ]

    result = engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_id, records=records)
    assert result.updated_count == 1
    assert store_id in result.store_ids

    # Verify stores.opened_on updated
    cur.execute("SELECT opened_on FROM stores WHERE store_id = ?", (str(store_id),))
    row = cur.fetchone()
    assert row[0] == "2026-06-01"

    # Verify canonical lineage persisted
    cur.execute("SELECT source_id, canonical_table, canonical_id FROM canonical_lineage")
    lin_row = cur.fetchone()
    assert lin_row[0] == "SRC-AUTH-STORE-OPENING"
    assert lin_row[1] == "core.stores"
    assert lin_row[2] == str(store_id)
    cur.execute(
        "SELECT source_id, opened_on FROM store_opening_authority_lineage "
        "WHERE source_snapshot_id = ? AND store_id = ?",
        (str(snapshot_id), str(store_id)),
    )
    assert cur.fetchone() == ("SRC-AUTH-STORE-OPENING", "2026-06-01")


def test_backfill_is_idempotent(test_db_conn):
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    cur = test_db_conn.cursor()
    cur.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        (str(store_id), str(tenant_id), "Test Store Beta"),
    )
    test_db_conn.commit()

    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn, schema="data_plane")
    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store_id),
            "opened_on": "2026-06-01",
        }
    ]

    res1 = engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_id, records=records)
    assert cur.execute("SELECT finished_at >= started_at FROM ingestion_runs").fetchone() == (1,)
    # Replays must preserve the completion time even much later.
    cur.execute(
        "UPDATE ingestion_runs SET started_at = '2025-12-31 23:59:59', finished_at = '2026-01-01 00:00:00'"
    )
    test_db_conn.commit()
    res2 = engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_id, records=records)
    assert cur.execute("SELECT finished_at FROM ingestion_runs").fetchone() == ("2026-01-01 00:00:00",)

    assert res1.updated_count == 1
    assert res2.updated_count == 1

    cur.execute("SELECT opened_on FROM stores WHERE store_id = ?", (str(store_id),))
    assert cur.fetchone()[0] == "2026-06-01"
    cur.execute("SELECT COUNT(*) FROM ingestion_runs")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT COUNT(*) FROM canonical_lineage")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT COUNT(*) FROM store_opening_authority_lineage")
    assert cur.fetchone()[0] == 1


@pytest.mark.parametrize("damaged", [
    "partial_replay", "other_snapshot", "other_tenant", "failed_run",
    "canonical_fingerprint", "authority_fingerprint", "missing_authority",
])
def test_legacy_run_requires_complete_scoped_replay(test_db_conn, damaged):
    tenant, snapshot = uuid.uuid4(), uuid.uuid4()
    stores = [uuid.uuid4(), uuid.uuid4()]
    test_db_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        [(str(store), str(tenant), "Beta") for store in stores],
    )
    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot),
            "tenant_id": str(tenant),
            "store_id": str(store),
            "opened_on": "2025-10-01",
        }
        for store in stores
    ]
    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn)
    engine.run_backfill(snapshot, tenant, records)
    test_db_conn.execute("UPDATE ingestion_runs SET finished_at = NULL")
    if damaged == "other_snapshot":
        test_db_conn.execute("UPDATE canonical_lineage SET source_snapshot_id = ?", (str(uuid.uuid4()),))
    elif damaged == "other_tenant":
        test_db_conn.execute("UPDATE canonical_lineage SET tenant_id = ?", (str(uuid.uuid4()),))
    elif damaged == "failed_run":
        test_db_conn.execute("UPDATE ingestion_runs SET status = 'FAILED'")
    elif damaged == "canonical_fingerprint":
        test_db_conn.execute("UPDATE canonical_lineage SET content_sha256 = ?", ("0" * 64,))
    elif damaged == "authority_fingerprint":
        test_db_conn.execute("UPDATE store_opening_authority_lineage SET content_sha256 = ?", ("0" * 64,))
    elif damaged == "missing_authority":
        test_db_conn.execute("DELETE FROM store_opening_authority_lineage")
    test_db_conn.commit()
    replay = records[:1] if damaged == "partial_replay" else records
    for dry_run in (True, False):
        with pytest.raises(UnauthoritativeStoreOpeningError):
            engine.run_backfill(snapshot, tenant, replay, dry_run=dry_run)
    assert test_db_conn.execute("SELECT finished_at FROM ingestion_runs").fetchone() == (None,)


@pytest.mark.parametrize("autocommit", [False, True])
def test_connector_completes_legacy_sqlite_run(test_db_conn, autocommit):
    if autocommit:
        test_db_conn.isolation_level = None
    tenant, snapshot, store = (uuid.uuid4() for _ in range(3))
    test_db_conn.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, 'Legacy')",
        (str(store), str(tenant)),
    )
    test_db_conn.commit()
    records = [{"source_id": "SRC-AUTH-STORE-OPENING", "snapshot_id": str(snapshot),
                "tenant_id": str(tenant), "store_id": str(store), "opened_on": "2025-10-01"}]
    connector = StoreOpeningAuthorityConnector(db_conn=test_db_conn)
    connector.backfill(snapshot, tenant, records)
    test_db_conn.execute("UPDATE ingestion_runs SET finished_at = NULL")
    test_db_conn.commit()
    before = test_db_conn.execute("SELECT * FROM canonical_lineage").fetchall()
    started = test_db_conn.execute("SELECT started_at FROM ingestion_runs").fetchone()[0]
    connector.backfill(snapshot, tenant, records, dry_run=True)
    assert test_db_conn.execute("SELECT finished_at FROM ingestion_runs").fetchone() == (None,)
    connector.backfill(snapshot, tenant, records)
    clocks = test_db_conn.execute("SELECT started_at, finished_at FROM ingestion_runs").fetchone()
    assert clocks[0] == started and clocks[1] >= started
    connector.backfill(snapshot, tenant, records)
    assert test_db_conn.execute("SELECT started_at, finished_at FROM ingestion_runs").fetchone() == clocks
    assert test_db_conn.execute("SELECT * FROM canonical_lineage").fetchall() == before


def test_completed_snapshot_preserves_its_membership(test_db_conn):
    tenant, snapshot = uuid.uuid4(), uuid.uuid4()
    store_ids = [uuid.uuid4() for _ in range(3)]
    records = [
        {"source_id": "SRC-AUTH-STORE-OPENING", "snapshot_id": str(snapshot),
         "tenant_id": str(tenant), "store_id": str(store), "opened_on": "2025-10-01"}
        for store in store_ids
    ]
    test_db_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        [(str(store), str(tenant), "Beta") for store in store_ids],
    )
    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn)
    engine.run_backfill(snapshot, tenant, records[:2], eligible_store_ids=store_ids[:2])
    engine.run_backfill(snapshot, tenant, records[:1], eligible_store_ids=store_ids[:1])
    with pytest.raises(UnauthoritativeStoreOpeningError, match="membership"):
        engine.run_backfill(snapshot, tenant, records)
    assert test_db_conn.execute("SELECT count(*) FROM stores WHERE opened_on IS NOT NULL").fetchone() == (2,)
    assert test_db_conn.execute("SELECT count(*) FROM canonical_lineage").fetchone() == (2,)


def test_fresh_run_cannot_take_another_runs_projection(test_db_conn):
    tenant, snapshot, store, prior_run = (uuid.uuid4() for _ in range(4))
    test_db_conn.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, 'Beta')",
        (str(store), str(tenant)),
    )
    test_db_conn.execute(
        "INSERT INTO ingestion_runs (run_id, source_database, source_kind, partition_key, status) "
        "VALUES (?, 'fongniao_prod', 'another_source', ?, 'SUCCEEDED')", (str(prior_run), str(tenant)),
    )
    test_db_conn.execute(
        "INSERT INTO canonical_lineage (source_snapshot_id, source_kind, source_id, content_sha256, "
        "run_id, tenant_id, canonical_table, canonical_id) "
        "VALUES (?, 'another_source', 'another_id', 'original', ?, ?, 'core.stores', ?)",
        (str(snapshot), str(prior_run), str(tenant), str(store)),
    )
    test_db_conn.commit()
    record = {"source_id": "SRC-AUTH-STORE-OPENING", "snapshot_id": str(snapshot),
              "tenant_id": str(tenant), "store_id": str(store), "opened_on": "2025-10-01"}
    with pytest.raises(sqlite3.IntegrityError):
        StoreOpeningBackfillEngine(db_conn=test_db_conn).run_backfill(snapshot, tenant, [record])
    assert test_db_conn.execute("SELECT content_sha256 FROM canonical_lineage").fetchone() == ("original",)
    assert test_db_conn.execute("SELECT run_id FROM ingestion_runs").fetchall() == [(str(prior_run),)]
    assert test_db_conn.execute("SELECT opened_on FROM stores").fetchone() == (None,)


def test_same_snapshot_conflict_fails_closed_and_rolls_back(test_db_conn):
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()
    cur = test_db_conn.cursor()
    cur.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        (str(store_id), str(tenant_id), "Immutable Authority Store"),
    )
    test_db_conn.commit()
    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn)
    base = {
        "source_id": "SRC-AUTH-STORE-OPENING",
        "snapshot_id": str(snapshot_id),
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": "2026-06-01",
    }
    engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_id, records=[base])

    conflicting = {**base, "opened_on": "2026-06-02"}
    with pytest.raises(
        UnauthoritativeStoreOpeningError,
        match="Conflicting authoritative opened_on",
    ):
        engine.run_backfill(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            records=[conflicting],
        )

    cur.execute("SELECT opened_on FROM stores WHERE store_id = ?", (str(store_id),))
    assert cur.fetchone()[0] == "2026-06-01"
    cur.execute("SELECT COUNT(*) FROM ingestion_runs")
    assert cur.fetchone()[0] == 1


def test_database_dry_run_requires_store_to_exist(test_db_conn):
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    with pytest.raises(TenantIsolationError, match="does not exist"):
        StoreOpeningBackfillEngine(db_conn=test_db_conn).run_backfill(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            records=[
                {
                    "source_id": "SRC-AUTH-STORE-OPENING",
                    "snapshot_id": str(snapshot_id),
                    "tenant_id": str(tenant_id),
                    "store_id": str(store_id),
                    "opened_on": "2026-06-01",
                }
            ],
            dry_run=True,
        )


def test_eligible_stores_missing_authority_fails_closed(test_db_conn):
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store1 = uuid.uuid4()
    store2 = uuid.uuid4()

    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store1),
            "opened_on": "2026-06-01",
        }
    ]

    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn, schema="data_plane")
    with pytest.raises(MissingStoreOpeningAuthorityError, match="Fail-closed triggered"):
        engine.run_backfill(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            records=records,
            eligible_store_ids=[store1, store2],
        )


def test_database_inventory_derives_missing_eligible_stores(test_db_conn):
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()
    test_db_conn.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        (str(store_id), str(tenant_id), "Missing Authority Store"),
    )
    test_db_conn.commit()

    with pytest.raises(MissingStoreOpeningAuthorityError, match=str(store_id)):
        StoreOpeningBackfillEngine(db_conn=test_db_conn).run_backfill(
            snapshot_id=uuid.uuid4(),
            tenant_id=tenant_id,
            records=[],
        )


def test_tenant_isolation_safety(test_db_conn):
    snapshot_id = uuid.uuid4()
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    store_id = uuid.uuid4()

    cur = test_db_conn.cursor()
    # Store belongs to Tenant B
    cur.execute(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        (str(store_id), str(tenant_b), "Tenant B Store"),
    )
    test_db_conn.commit()

    engine = StoreOpeningBackfillEngine(db_conn=test_db_conn, schema="data_plane")
    # Attempting to backfill under Tenant A
    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_a),
            "store_id": str(store_id),
            "opened_on": "2026-06-01",
        }
    ]

    with pytest.raises(TenantIsolationError, match="belongs to tenant"):
        engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_a, records=records)


def test_unseeded_store_fails_closed_in_memory():
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    engine = StoreOpeningBackfillEngine(db_conn=None)
    records = [
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store_id),
            "opened_on": "2026-06-01",
        }
    ]
    with pytest.raises(TenantIsolationError, match="does not exist in store inventory"):
        engine.run_backfill(snapshot_id=snapshot_id, tenant_id=tenant_id, records=records)


def test_cli_runner_and_connector_facade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for env_name in (
        "ODAY_DATABASE_URL",
        "ODP_DATABASE_URL",
        "INTAKE_TEST_DATABASE_URL",
    ):
        monkeypatch.delenv(env_name, raising=False)
    snapshot_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    store_id = uuid.uuid4()

    input_file = tmp_path / "opening_records.json"
    input_file.write_text(
        json.dumps(
            [
                {
                    "source_id": "SRC-AUTH-STORE-OPENING",
                    "snapshot_id": str(snapshot_id),
                    "tenant_id": str(tenant_id),
                    "store_id": str(store_id),
                    "opened_on": "2026-05-20",
                }
            ]
        ),
        encoding="utf-8",
    )

    connector = StoreOpeningAuthorityConnector()
    val = connector.validate_record(
        {
            "source_id": "SRC-AUTH-STORE-OPENING",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store_id),
            "opened_on": "2026-05-20",
        }
    )
    assert val.opened_on == date(2026, 5, 20)

    # Test CLI dry run
    code_dry = cli_main(
        [
            "--tenant-id",
            str(tenant_id),
            "--snapshot-id",
            str(snapshot_id),
            "--input-json",
            str(input_file),
            "--dry-run",
        ]
    )
    assert code_dry == 1

    # Test CLI fail-closed without --dry-run and without DB connection
    code_no_db = cli_main(
        [
            "--tenant-id",
            str(tenant_id),
            "--snapshot-id",
            str(snapshot_id),
            "--input-json",
            str(input_file),
        ]
    )
    assert code_no_db == 1


# -----------------------------------------------------------------------------
# PostgreSQL Real Schema Integration Tests
# -----------------------------------------------------------------------------
@pytest.mark.requires_live_env
def test_postgresql_store_opening_backfill_and_lineage(intake_blank_db):
    """Apply production DDL on disposable PG16 and prove authority/replay/conflict."""
    migration_root = Path("infra/db/migrations")
    with intake_blank_db.connect(autocommit=True) as conn:
        canonical_ddl = (
            migration_root / "000002_data_domain_canonical_entities.sql"
        ).read_text()
        # pgserver bundles PostgreSQL 16 but not contrib/PostGIS. Preserve the
        # production DDL apart from equivalent test-only UUID defaults and
            # inert geometry storage; 000010 itself is always applied verbatim.
        canonical_ddl = canonical_ddl.replace(
            'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";',
            "",
        ).replace(
            'CREATE EXTENSION IF NOT EXISTS "postgis";',
            "",
        )
        canonical_ddl = canonical_ddl.replace(
            "uuid_generate_v4()",
            "gen_random_uuid()",
        )
        canonical_ddl = canonical_ddl.replace(
            "GEOMETRY(Point, 4326)",
            "TEXT",
        ).replace(
            "GEOMETRY(Polygon, 4326)",
            "TEXT",
        )
        canonical_ddl = canonical_ddl.replace(
            "CREATE INDEX IF NOT EXISTS idx_address_locations_geom "
            "ON core.address_locations USING GIST(geom);",
            "",
        ).replace(
            "CREATE INDEX IF NOT EXISTS idx_h3_cells_geom "
            "ON geo.h3_cells USING GIST(geom);",
            "",
        )
        conn.execute(canonical_ddl)
        intake_ddl = (
            migration_root / "assisted_listing_intake" / "001_baseline.sql"
        ).read_text()
        conn.execute("CREATE SCHEMA IF NOT EXISTS intake")
        for table_name in ("source_registry", "intakes", "source_snapshots"):
            marker = f"CREATE TABLE IF NOT EXISTS intake.{table_name} ("
            start = intake_ddl.index(marker)
            end = intake_ddl.index("\n);", start) + 3
            conn.execute(intake_ddl[start:end])
        # data_plane tables come from their owner, the data-platform control
        # schema (its full install needs later canonical tables than 000002).
        control_ddl = CONTROL_SCHEMA_SQL.replace("{{control_schema}}", "data_plane")
        conn.execute("CREATE SCHEMA IF NOT EXISTS data_plane")
        for table_name in ("ingestion_runs", "canonical_lineage"):
            marker = f"CREATE TABLE IF NOT EXISTS data_plane.{table_name} ("
            start = control_ddl.index(marker)
            end = control_ddl.index("\n);", start) + 3
            conn.execute(control_ddl[start:end])
        conn.execute(
            (migration_root / "000010_store_opening_authority_lineage.sql").read_text()
        )

        cur = conn.cursor()
        tenant_id = uuid.uuid4()
        brand_id = uuid.uuid4()
        store_id = uuid.uuid4()
        snapshot_id_1 = uuid.uuid4()
        intake_id = uuid.uuid4()
        policy_owner = uuid.uuid4()
        source_id = "SRC-AUTH-STORE-OPENING"

        cur.execute(
            "INSERT INTO core.tenants (tenant_id, tenant_name) VALUES (%s, 'Test Tenant')",
            (tenant_id,),
        )
        cur.execute(
            "INSERT INTO core.brands "
            "(brand_id, tenant_id, brand_code, brand_name) "
            "VALUES (%s, %s, 'test-brand', 'Test Brand')",
            (brand_id, tenant_id),
        )
        cur.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, store_name, opened_on) VALUES (%s, %s, %s, 'PG Store Test', NULL)",
            (store_id, tenant_id, brand_id),
        )
        cur.execute(
            """
            INSERT INTO intake.source_registry (
                source_id, display_name, canonicalization_rule_version,
                retrieval_mode, legal_approval_ref, policy_owner_subject_id,
                kill_switch, production_enabled
            ) VALUES (%s, 'Opening Authority', 'v1', 'APPROVED_RETRIEVAL',
                      'LEGAL-OPEN-001', %s, FALSE, TRUE)
            """,
            (source_id, policy_owner),
        )
        cur.execute(
            """
            INSERT INTO intake.intakes (
                intake_id, tenant_id, submitter_subject_id, intake_method,
                source_id, source_policy_state, processing_state, correlation_id
            ) VALUES (%s, %s, %s, 'APPROVED_FEED', %s,
                      'APPROVED_RETRIEVAL', 'READY', %s)
            """,
            (intake_id, tenant_id, policy_owner, source_id, uuid.uuid4()),
        )
        cur.execute(
            """
            INSERT INTO intake.source_snapshots (
                source_snapshot_id, tenant_id, intake_id, source_id,
                raw_object_uri, content_sha256, media_type, byte_length,
                captured_at, observed_at, capture_method, retention_class,
                encryption_key_ref
            ) VALUES (%s, %s, %s, %s, 'gs://authority/snapshot-1',
                      %s, 'application/json', 1, now(), now(),
                      'APPROVED_FEED', 'BUSINESS_5Y', 'kms://test')
            """,
            (snapshot_id_1, tenant_id, intake_id, source_id, "a" * 64),
        )

        engine = StoreOpeningBackfillEngine(db_conn=conn, schema="data_plane")
        records = [
            {
                "source_id": source_id,
                "snapshot_id": str(snapshot_id_1),
                "tenant_id": str(tenant_id),
                "store_id": str(store_id),
                "opened_on": "2026-04-12",
                "authority_type": "APPROVED_GOVERNMENT_REGISTRY",
            }
        ]

        res = engine.run_backfill(snapshot_id=snapshot_id_1, tenant_id=tenant_id, records=records)
        assert res.updated_count == 1

        # 1. Assert core.stores.opened_on was persisted in PostgreSQL
        cur.execute("SELECT opened_on FROM core.stores WHERE store_id = %s", (store_id,))
        assert cur.fetchone()[0] == date(2026, 4, 12)

        # 2. Assert data_plane.canonical_lineage was written with valid ingestion_runs FK
        cur.execute(
            "SELECT source_id, canonical_table, run_id FROM data_plane.canonical_lineage WHERE source_snapshot_id = %s AND canonical_id = %s",
            (snapshot_id_1, store_id),
        )
        lin_row = cur.fetchone()
        assert lin_row is not None
        assert lin_row[0] == "SRC-AUTH-STORE-OPENING"
        assert lin_row[1] == "core.stores"

        # 3. Assert intake.store_opening_authority_lineage was written
        cur.execute(
            "SELECT opened_on, authority_type FROM intake.store_opening_authority_lineage WHERE source_snapshot_id = %s AND store_id = %s",
            (snapshot_id_1, store_id),
        )
        intake_row = cur.fetchone()
        assert intake_row is not None
        assert intake_row[0] == date(2026, 4, 12)

        # A legacy success has no finish timestamp. A validated replay records
        # its actual completion now; future replays retain that timestamp.
        run_id = lin_row[2]
        clocks = "SELECT started_at, finished_at FROM data_plane.ingestion_runs WHERE run_id = %s"
        started, finished = cur.execute(clocks, (run_id,)).fetchone()
        assert started <= finished
        cur.execute("UPDATE data_plane.ingestion_runs SET finished_at = NULL WHERE run_id = %s", (run_id,))
        engine.run_backfill(snapshot_id_1, tenant_id, records, dry_run=True)
        assert cur.execute(clocks, (run_id,)).fetchone() == (started, None)
        engine.run_backfill(snapshot_id_1, tenant_id, records)
        recovered = cur.execute(clocks, (run_id,)).fetchone()
        assert recovered[0] == started and recovered[1] >= finished

        # 4. Prove replay idempotency (re-run same snapshot)
        res_replay = engine.run_backfill(snapshot_id=snapshot_id_1, tenant_id=tenant_id, records=records)
        assert res_replay.updated_count == 1
        assert cur.execute(clocks, (run_id,)).fetchone() == recovered

        cur.execute(
            "SELECT COUNT(*) FROM intake.store_opening_authority_lineage WHERE source_snapshot_id = %s AND store_id = %s",
            (snapshot_id_1, store_id),
        )
        assert cur.fetchone()[0] == 1

        # 5. A later snapshot cannot silently rewrite the immutable opening date.
        snapshot_id_2 = uuid.uuid4()
        cur.execute(
            """
            INSERT INTO intake.source_snapshots (
                source_snapshot_id, tenant_id, intake_id, source_id,
                raw_object_uri, content_sha256, media_type, byte_length,
                captured_at, observed_at, capture_method, retention_class,
                encryption_key_ref
            ) VALUES (%s, %s, %s, %s, 'gs://authority/snapshot-2',
                      %s, 'application/json', 1, now(), now(),
                      'APPROVED_FEED', 'BUSINESS_5Y', 'kms://test')
            """,
            (snapshot_id_2, tenant_id, intake_id, source_id, "b" * 64),
        )
        records_snap2 = [
            {
                "source_id": source_id,
                "snapshot_id": str(snapshot_id_2),
                "tenant_id": str(tenant_id),
                "store_id": str(store_id),
                "opened_on": "2026-04-15",
            }
        ]
        with pytest.raises(
            UnauthoritativeStoreOpeningError,
            match="Conflicting authoritative opened_on",
        ):
            engine.run_backfill(
                snapshot_id=snapshot_id_2,
                tenant_id=tenant_id,
                records=records_snap2,
            )

        cur.execute("SELECT opened_on FROM core.stores WHERE store_id = %s", (store_id,))
        assert cur.fetchone()[0] == date(2026, 4, 12)

        cur.execute(
            "SELECT COUNT(*) FROM intake.store_opening_authority_lineage WHERE store_id = %s",
            (store_id,),
        )
        assert cur.fetchone()[0] == 1

        assert cur.execute("SELECT count(*) FROM data_plane.ingestion_runs").fetchone() == (1,)

        # 6. Two real concurrent transactions cannot persist conflicting
        # canonical dates or split the canonical and authority lineage.
        concurrent_store_id = uuid.uuid4()
        concurrent_snapshots = (uuid.uuid4(), uuid.uuid4())
        concurrent_dates = ("2026-05-01", "2026-05-02")
        cur.execute(
            "INSERT INTO core.stores "
            "(store_id, tenant_id, brand_id, store_name, opened_on) "
            "VALUES (%s, %s, %s, 'Concurrent PG Store', NULL)",
            (concurrent_store_id, tenant_id, brand_id),
        )
        for index, concurrent_snapshot_id in enumerate(concurrent_snapshots):
            cur.execute(
                """
                INSERT INTO intake.source_snapshots (
                    source_snapshot_id, tenant_id, intake_id, source_id,
                    raw_object_uri, content_sha256, media_type, byte_length,
                    captured_at, observed_at, capture_method, retention_class,
                    encryption_key_ref
                ) VALUES (%s, %s, %s, %s, %s, %s, 'application/json', 1,
                          now(), now(), 'APPROVED_FEED', 'BUSINESS_5Y',
                          'kms://test')
                """,
                (
                    concurrent_snapshot_id,
                    tenant_id,
                    intake_id,
                    source_id,
                    f"gs://authority/concurrent-{index}",
                    str(index + 1) * 64,
                ),
            )

        start = threading.Barrier(2)

        def run_concurrent_writer(writer_index):
            record = {
                "source_id": source_id,
                "snapshot_id": str(concurrent_snapshots[writer_index]),
                "tenant_id": str(tenant_id),
                "store_id": str(concurrent_store_id),
                "opened_on": concurrent_dates[writer_index],
            }
            with intake_blank_db.connect(autocommit=False) as writer_conn:
                writer_engine = StoreOpeningBackfillEngine(
                    db_conn=writer_conn,
                    schema="data_plane",
                )
                start.wait(timeout=10)
                try:
                    writer_engine.run_backfill(
                        snapshot_id=concurrent_snapshots[writer_index],
                        tenant_id=tenant_id,
                        records=[record],
                    )
                except UnauthoritativeStoreOpeningError:
                    return ("rejected", writer_index)
                return ("persisted", writer_index)

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(run_concurrent_writer, (0, 1)))

        assert sorted(outcome for outcome, _ in outcomes) == [
            "persisted",
            "rejected",
        ]
        winner_index = next(
            writer_index
            for outcome, writer_index in outcomes
            if outcome == "persisted"
        )
        winner_snapshot = concurrent_snapshots[winner_index]
        winner_date = date.fromisoformat(concurrent_dates[winner_index])

        cur.execute(
            "SELECT opened_on FROM core.stores WHERE store_id = %s",
            (concurrent_store_id,),
        )
        assert cur.fetchone()[0] == winner_date
        cur.execute(
            """
            SELECT source_snapshot_id, content_sha256
            FROM data_plane.canonical_lineage
            WHERE canonical_table = 'core.stores' AND canonical_id = %s
            """,
            (concurrent_store_id,),
        )
        canonical_rows = cur.fetchall()
        cur.execute(
            """
            SELECT source_snapshot_id, opened_on, content_sha256
            FROM intake.store_opening_authority_lineage
            WHERE store_id = %s
            """,
            (concurrent_store_id,),
        )
        authority_rows = cur.fetchall()
        assert len(canonical_rows) == 1
        assert len(authority_rows) == 1
        assert canonical_rows[0][0] == winner_snapshot
        assert authority_rows[0][0] == winner_snapshot
        assert authority_rows[0][1] == winner_date
        assert canonical_rows[0][1] == authority_rows[0][2]


# -----------------------------------------------------------------------------
# Real Alembic chain + intake RLS (ODP-STORE-OPENING-LINEAGE-MIGRATION-261208)
# -----------------------------------------------------------------------------
LEDGER = "intake.store_opening_authority_lineage"


def _alembic_upgrade(database, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(REPO_ROOT / "infra" / "db" / "migrations" / "alembic.ini"))
    config.set_main_option(
        "sqlalchemy.url", database.url(driver="psycopg").replace("%", "%%")
    )
    command.upgrade(config, revision)


def _alembic_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(REPO_ROOT / "infra" / "db" / "migrations" / "alembic.ini"))
    return ScriptDirectory.from_config(config).get_current_head()


def _regclass(conn, name: str):
    return conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0]


def _stamped_intake_database(database) -> None:
    """An existing environment: Alembic at 0032 with the intake stack applied,
    then upgraded to head the way the migration runner does on every deploy."""
    from shared.infrastructure.persistence.assisted_listing_intake import (
        apply_upgrade_to_database,
    )

    _alembic_upgrade(database, "0032")
    apply_upgrade_to_database(database.url())
    with database.connect() as conn:
        assert _regclass(conn, "intake.source_snapshots") is not None
        assert _regclass(conn, "intake.source_registry") is not None
        assert _regclass(conn, "core.tenants") is not None
        assert _regclass(conn, "core.stores") is not None
        assert _regclass(conn, LEDGER) is None
    _alembic_upgrade(database, "head")


@pytest.mark.requires_live_env
def test_alembic_head_creates_lineage_ledger_on_intake_database(intake_blank_db):
    _stamped_intake_database(intake_blank_db)
    with intake_blank_db.connect() as conn:
        assert _regclass(conn, LEDGER) == LEDGER
        assert (
            conn.execute(
                "SELECT version_num FROM public.oday_plus_alembic_version"
            ).fetchone()[0]
            == _alembic_head()
            == "0033"
        )
        foreign_tables = {
            row[0]
            for row in conn.execute(
                "SELECT confrelid::regclass::text FROM pg_constraint "
                "WHERE conrelid = %s::regclass AND contype = 'f'",
                (LEDGER,),
            )
        }
        assert foreign_tables == {
            "intake.source_snapshots",
            "intake.source_registry",
            "core.tenants",
            "core.stores",
        }
        # data_plane stays owned by the data-platform control schema.
        assert _regclass(conn, "data_plane.ingestion_runs") is None


@pytest.mark.requires_live_env
def test_alembic_full_path_without_intake_skips_ledger_until_reapplied(intake_blank_db):
    """Full path on an empty database: the intake stack runs after Alembic, so
    0033 must not fail or invent intake DDL; the documented order is to
    re-apply 000010 once the intake stack exists."""
    from shared.infrastructure.persistence.assisted_listing_intake import (
        apply_upgrade_to_database,
    )

    _alembic_upgrade(intake_blank_db, "head")
    with intake_blank_db.connect() as conn:
        assert _regclass(conn, "intake.source_snapshots") is None
        assert _regclass(conn, LEDGER) is None
    apply_upgrade_to_database(intake_blank_db.url())
    with intake_blank_db.connect() as conn:
        assert _regclass(conn, LEDGER) is None
        for _ in range(2):
            conn.execute(LINEAGE_SQL_PATH.read_text(encoding="utf-8"))
        assert _regclass(conn, LEDGER) == LEDGER


@pytest.mark.requires_live_env
def test_partial_intake_context_rejects_lineage_revision(intake_blank_db):
    import psycopg

    _alembic_upgrade(intake_blank_db, "0032")
    with intake_blank_db.connect() as conn:
        conn.execute("CREATE SCHEMA intake")
        conn.execute("CREATE TABLE intake.source_registry (source_id text PRIMARY KEY)")
    with pytest.raises(Exception) as error:
        _alembic_upgrade(intake_blank_db, "head")
    cause = error.value
    while cause is not None and not isinstance(cause, psycopg.Error):
        cause = cause.__cause__ or getattr(cause, "orig", None)
    assert cause is not None and cause.sqlstate == "55000"
    with intake_blank_db.connect() as conn:
        assert _regclass(conn, LEDGER) is None
        assert (
            conn.execute(
                "SELECT version_num FROM public.oday_plus_alembic_version"
            ).fetchone()[0]
            == "0032"
        )


def _role_url(database, role: str, password: str) -> str:
    from urllib.parse import quote, urlsplit, urlunsplit

    parts = urlsplit(database.url())
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = f"{quote(role, safe='')}:{quote(password, safe='')}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@pytest.mark.requires_live_env
def test_cli_backfill_under_intake_rls_as_non_superuser(intake_blank_db, tmp_path, capsys):
    """The official CLI must bind the tenant before the RLS-scoped source
    lookup; an approved source passes and an unapproved one fails closed."""
    _stamped_intake_database(intake_blank_db)
    tenant_id, other_tenant, brand_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    approved_store, unapproved_store = uuid.uuid4(), uuid.uuid4()
    approved_snapshot, unapproved_snapshot = uuid.uuid4(), uuid.uuid4()
    owner = uuid.uuid4()
    approved_source, unapproved_source = "SRC-AUTH-STORE-OPENING", "SRC-GOVT-STORE-REGISTRY"
    role = f"store_opening_cli_{uuid.uuid4().hex[:10]}"
    password = uuid.uuid4().hex

    with intake_blank_db.connect() as conn:
        conn.execute(CONTROL_SCHEMA_SQL.replace("{{control_schema}}", "data_plane"))
        for tenant in (tenant_id, other_tenant):
            conn.execute(
                "INSERT INTO core.tenants (tenant_id, tenant_name) VALUES (%s, %s)",
                (tenant, f"Synthetic {tenant}"),
            )
        conn.execute(
            "INSERT INTO core.brands (brand_id, tenant_id, brand_code, brand_name) "
            "VALUES (%s, %s, 'opening-brand', 'Opening Brand')",
            (brand_id, tenant_id),
        )
        for store in (approved_store, unapproved_store):
            conn.execute(
                "INSERT INTO core.stores (store_id, tenant_id, brand_id, store_name, opened_on) "
                "VALUES (%s, %s, %s, %s, NULL)",
                (store, tenant_id, brand_id, f"Store {store}"),
            )
        for source_id, enabled in ((approved_source, True), (unapproved_source, False)):
            conn.execute(
                "INSERT INTO intake.source_registry (source_id, display_name, "
                "canonicalization_rule_version, retrieval_mode, legal_approval_ref, "
                "policy_owner_subject_id, kill_switch, production_enabled) "
                "VALUES (%s, %s, 'v1', 'APPROVED_RETRIEVAL', 'LEGAL-OPEN-001', %s, FALSE, %s)",
                (source_id, source_id, owner, enabled),
            )
        for snapshot_id, source_id in (
            (approved_snapshot, approved_source),
            (unapproved_snapshot, unapproved_source),
        ):
            intake_id = uuid.uuid4()
            conn.execute(
                "INSERT INTO intake.intakes (intake_id, tenant_id, submitter_subject_id, "
                "intake_method, source_id, source_policy_state, processing_state, correlation_id) "
                "VALUES (%s, %s, %s, 'APPROVED_FEED', %s, 'APPROVED_RETRIEVAL', 'READY', %s)",
                (intake_id, tenant_id, owner, source_id, uuid.uuid4()),
            )
            conn.execute(
                "INSERT INTO intake.source_snapshots (source_snapshot_id, tenant_id, intake_id, "
                "source_id, raw_object_uri, content_sha256, media_type, byte_length, "
                "captured_at, observed_at, capture_method, retention_class, encryption_key_ref) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'application/json', 1, now(), now(), "
                "'APPROVED_FEED', 'BUSINESS_5Y', 'kms://synthetic')",
                (snapshot_id, tenant_id, intake_id, source_id,
                 f"gs://synthetic/{snapshot_id}", "c" * 64),
            )
        from psycopg import sql

        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        conn.execute(f'GRANT USAGE ON SCHEMA core, intake, data_plane TO "{role}"')
        conn.execute(f'GRANT SELECT, UPDATE ON core.stores TO "{role}"')
        conn.execute(
            f'GRANT SELECT ON intake.source_snapshots, intake.source_registry TO "{role}"'
        )
        conn.execute(
            f'GRANT SELECT, INSERT ON {LEDGER}, data_plane.ingestion_runs TO "{role}"'
        )
        conn.execute(
            f'GRANT SELECT, INSERT, UPDATE ON data_plane.canonical_lineage TO "{role}"'
        )

    role_url = _role_url(intake_blank_db, role, password)
    try:
        import psycopg

        # The role is really subject to intake RLS: with no tenant bound it
        # sees none of the tenant's snapshots (the pre-fix CLI behaviour).
        with psycopg.connect(role_url, autocommit=True) as probe:
            assert probe.execute(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ).fetchone() == (False, False)
            assert probe.execute("SELECT count(*) FROM intake.source_snapshots").fetchone()[0] == 0

        def run_cli(snapshot_id, source_id, store_id, name):
            input_file = tmp_path / f"{name}.json"
            input_file.write_text(
                json.dumps([{
                    "source_id": source_id,
                    "snapshot_id": str(snapshot_id),
                    "tenant_id": str(tenant_id),
                    "store_id": str(store_id),
                    "opened_on": "2026-03-14",
                    "authority_type": "APPROVED_GOVERNMENT_REGISTRY",
                }]),
                encoding="utf-8",
            )
            # Scope each run to its own store; the other store is deliberately
            # left without an opening date by the unapproved run.
            eligible_file = tmp_path / f"{name}-eligible.json"
            eligible_file.write_text(json.dumps([str(store_id)]), encoding="utf-8")
            return cli_main([
                "--tenant-id", str(tenant_id),
                "--snapshot-id", str(snapshot_id),
                "--input-json", str(input_file),
                "--eligible-stores-json", str(eligible_file),
                "--db-url", role_url,
            ])

        assert run_cli(approved_snapshot, approved_source, approved_store, "approved") == 0, (
            capsys.readouterr().err
        )
        capsys.readouterr()
        assert run_cli(approved_snapshot, approved_source, approved_store, "existing") == 0
        # The original CLI role can create and replay completed runs with its
        # original grants. Repairing an old clock requires only column UPDATE.
        with intake_blank_db.connect() as conn:
            conn.execute("UPDATE data_plane.ingestion_runs SET finished_at = NULL")
        assert run_cli(approved_snapshot, approved_source, approved_store, "legacy-no-update") != 0
        with intake_blank_db.connect() as conn:
            assert conn.execute("SELECT finished_at FROM data_plane.ingestion_runs").fetchone() == (None,)
            conn.execute(f'GRANT UPDATE (finished_at) ON data_plane.ingestion_runs TO "{role}"')
        assert run_cli(approved_snapshot, approved_source, approved_store, "legacy") == 0
        capsys.readouterr()
        assert run_cli(unapproved_snapshot, unapproved_source, unapproved_store, "unapproved") == 1
        assert "not bound to an enabled, approved source registry identity" in (
            capsys.readouterr().err
        )

        with intake_blank_db.connect() as conn:
            opened = dict(conn.execute(
                "SELECT store_id, opened_on FROM core.stores WHERE store_id = ANY(%s)",
                ([approved_store, unapproved_store],),
            ).fetchall())
            assert opened == {approved_store: date(2026, 3, 14), unapproved_store: None}
            assert conn.execute(
                f"SELECT source_snapshot_id, source_id, tenant_id FROM {LEDGER}"
            ).fetchall() == [(approved_snapshot, approved_source, tenant_id)]
            assert conn.execute(
                "SELECT count(*) FROM data_plane.canonical_lineage WHERE canonical_id = %s",
                (unapproved_store,),
            ).fetchone()[0] == 0
    finally:
        with intake_blank_db.connect() as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s",
                (role,),
            )
            conn.execute(f'DROP OWNED BY "{role}"')
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
