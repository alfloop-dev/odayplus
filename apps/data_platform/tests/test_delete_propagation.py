"""Delete / tombstone propagation in the data-plane landing layer.

Scope limit, stated so these results are not over-read. Everything here is
offline: synthetic envelopes, a disposable PostgreSQL 16 cluster provisioned by
``pgserver``, and a minimal stand-in for the canonical entity schema that is
faithful only in the keys ``sql/control_schema.sql`` actually references. No
upstream change stream is opened, no credential is read, and no live row is
deleted. Passing here says the offline delete semantics hold; it says nothing
about the Phase 34B CDC adapter, its live latency, or the H07 source decision.

The suite is three layers, because the guarantees live in three places:

* pure decision semantics (ordering, idempotency, tenant binding),
* the SQL each decision emits (predicates and the version guard),
* and an end-to-end run on a real PostgreSQL server, which is the only layer
  that can prove a row is actually gone and stays gone across a restart.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from psycopg import sql

from apps.data_platform.contracts import QuarantineReason, SourceKind
from apps.data_platform.deletion import (
    DeleteEvent,
    DeleteOutcome,
    DeletePropagationMode,
    DeleteScope,
    RETAINED_CANONICAL_TABLES,
    canonical_lock_key,
    decide_delete,
    envelope_version,
    plan_purge,
    purgeable_tables,
    resolve_delete_tenant,
    scope_lock_key,
    suppresses_upsert,
    version_from_timestamp,
)
from apps.data_platform.identifiers import (
    brand_id_for_merchant,
    store_id_for_place,
    tenant_id_for_merchant,
    transaction_id_for_source,
)
from apps.data_platform.serialization import aggregate_checksum
from apps.data_platform.source import envelope_for_document
from apps.data_platform.store import PsycopgCanonicalStore

CONTROL_SCHEMA = "data_plane"
OBSERVED_AT = datetime(2026, 7, 24, 12, tzinfo=UTC)
TENANT_A = UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = UUID("00000000-0000-4000-8000-00000000000b")


def _schema_sql() -> str:
    return (
        Path(__file__).parents[1].joinpath("sql", "control_schema.sql").read_text(encoding="utf-8")
    )


def _version(moment: datetime) -> int:
    return version_from_timestamp(moment)


# ---------------------------------------------------------------------------
# 1. Decision semantics: ordering, idempotency and tenant binding
# ---------------------------------------------------------------------------


def test_replayed_delete_is_idempotent_and_a_late_older_delete_never_regresses() -> None:
    recorded = _version(datetime(2026, 7, 20, tzinfo=UTC))
    newer = _version(datetime(2026, 7, 21, tzinfo=UTC))
    older = _version(datetime(2026, 7, 19, tzinfo=UTC))

    replay = decide_delete(
        requested_version=recorded, recorded_version=recorded, downstream_target_count=1
    )
    late = decide_delete(
        requested_version=older, recorded_version=recorded, downstream_target_count=1
    )
    advance = decide_delete(
        requested_version=newer, recorded_version=recorded, downstream_target_count=1
    )

    assert replay.outcome is DeleteOutcome.REPLAYED
    # A replay still converges the sink rather than being skipped outright, so a
    # partially applied earlier attempt cannot leave rows behind forever.
    assert replay.records_tombstone and replay.purges_rows
    assert late.outcome is DeleteOutcome.STALE_IGNORED
    assert not late.records_tombstone and not late.purges_rows
    assert advance.outcome is DeleteOutcome.APPLIED


def test_delete_without_an_orderable_source_version_is_refused() -> None:
    for requested in (None, -1):
        decision = decide_delete(
            requested_version=requested,
            recorded_version=None,
            downstream_target_count=3,
        )
        assert decision.outcome is DeleteOutcome.REJECTED_UNKNOWN_VERSION
        assert not decision.records_tombstone
        assert not decision.purges_rows


def test_missing_downstream_data_still_records_a_tombstone() -> None:
    decision = decide_delete(
        requested_version=_version(OBSERVED_AT),
        recorded_version=None,
        downstream_target_count=0,
    )

    assert decision.outcome is DeleteOutcome.ABSENT_TOMBSTONED
    # Nothing to purge, but the tombstone must exist or a later replay of the
    # pre-delete document would land the entity after it was deleted.
    assert decision.records_tombstone
    assert not decision.purges_rows


def test_a_delete_is_bound_to_exactly_one_owning_tenant() -> None:
    declared_owner = resolve_delete_tenant(TENANT_A, [TENANT_A])
    foreign = resolve_delete_tenant(TENANT_B, [TENANT_A])
    inferred = resolve_delete_tenant(None, [TENANT_A, TENANT_A])
    ambiguous = resolve_delete_tenant(None, [TENANT_A, TENANT_B])
    orphan = resolve_delete_tenant(None, [])

    assert declared_owner.resolved and declared_owner.tenant_id == TENANT_A
    assert foreign.outcome is DeleteOutcome.REJECTED_TENANT_BOUNDARY
    assert foreign.tenant_id is None
    assert inferred.resolved and inferred.tenant_id == TENANT_A
    assert ambiguous.outcome is DeleteOutcome.REJECTED_AMBIGUOUS_TENANT
    assert orphan.outcome is DeleteOutcome.REJECTED_UNRESOLVED_TENANT


def test_the_scope_lock_key_separates_tenants_kinds_and_identities() -> None:
    base = scope_lock_key(TENANT_A, SourceKind.CAMPAIGN, "campaign-1")

    assert base == scope_lock_key(TENANT_A, SourceKind.CAMPAIGN, "campaign-1")
    # Each component of the delete scope has to move the key, or the
    # coordination would either miss a real conflict or serialise a tenant
    # against another tenant's unrelated identity.
    assert base != scope_lock_key(TENANT_B, SourceKind.CAMPAIGN, "campaign-1")
    assert base != scope_lock_key(TENANT_A, SourceKind.PRODUCT, "campaign-1")
    assert base != scope_lock_key(TENANT_A, SourceKind.CAMPAIGN, "campaign-2")
    # pg_advisory_xact_lock takes a signed 64-bit key; anything wider is
    # rejected by the server rather than silently truncated.
    assert -(2**63) <= base < 2**63


def test_canonical_lock_key_domain_separation_and_determinism() -> None:
    target_id = UUID("00000000-0000-4000-8000-000000000101")
    base = canonical_lock_key(TENANT_A, "core.transactions", target_id)

    assert base == canonical_lock_key(TENANT_A, "core.transactions", target_id)
    assert base != canonical_lock_key(TENANT_B, "core.transactions", target_id)
    assert base != canonical_lock_key(TENANT_A, "core.machines", target_id)
    assert base != canonical_lock_key(
        TENANT_A, "core.transactions", UUID("00000000-0000-4000-8000-000000000102")
    )
    # Distinct domain from scope_lock_key
    assert base != scope_lock_key(TENANT_A, SourceKind.TRANSACTION, str(target_id))
    assert -(2**63) <= base < 2**63


def test_an_unknown_or_older_version_can_never_resurrect_a_deleted_entity() -> None:
    deleted_at = _version(datetime(2026, 7, 20, tzinfo=UTC))

    assert suppresses_upsert(deleted_at, None) is True
    assert suppresses_upsert(deleted_at, deleted_at - 1) is True
    assert suppresses_upsert(deleted_at, deleted_at) is True
    assert suppresses_upsert(deleted_at, deleted_at + 1) is False
    assert suppresses_upsert(None, None) is False


def test_envelope_version_ignores_ingestion_time() -> None:
    dated = envelope_for_document(
        SourceKind.CAMPAIGN,
        {"_id": "campaign-1", "merchant": "merchant-1", "offerName": "A",
         "updatedAt": "2026-07-20T00:00:00Z"},
        run_id=str(uuid.uuid4()),
        observed_at=OBSERVED_AT,
    )
    undated = envelope_for_document(
        SourceKind.PRODUCT,
        {"_id": "product-1", "merchant": "merchant-1", "title": "T"},
        run_id=str(uuid.uuid4()),
        observed_at=OBSERVED_AT,
    )

    assert envelope_version(dated) == _version(datetime(2026, 7, 20, tzinfo=UTC))
    # observed_at is when this pipeline read the record, not when the source
    # changed; using it would make any replay look newer than the delete.
    assert envelope_version(undated) is None


def test_purge_plan_scopes_every_statement_and_retains_identity_tables() -> None:
    snapshot = UUID("00000000-0000-4000-8000-000000000101")
    store_id = UUID("00000000-0000-4000-8000-000000000102")
    plan = plan_purge(
        [
            (f"{CONTROL_SCHEMA}.domain_inputs", snapshot),
            ("core.stores", store_id),
            ("public.some_unregistered_table", store_id),
        ],
        tenant_id=TENANT_A,
        control_schema=CONTROL_SCHEMA,
    )

    assert len(plan.statements) == 1
    statement, params = plan.statements[0]
    assert "tenant_id = %s" in statement
    assert params == (snapshot, TENANT_A)
    # Identity tables and any table not in the registry are reported, never
    # turned into DELETE SQL built from a name that came out of the database.
    assert plan.retained_targets == ("core.stores", "public.some_unregistered_table")
    assert RETAINED_CANONICAL_TABLES.isdisjoint(purgeable_tables(CONTROL_SCHEMA))


def test_every_purge_statement_carries_a_tenant_predicate() -> None:
    targets = [
        (table, UUID("00000000-0000-4000-8000-000000000103"))
        for table in sorted(purgeable_tables(CONTROL_SCHEMA))
    ]
    plan = plan_purge(targets, tenant_id=TENANT_A, control_schema=CONTROL_SCHEMA)

    assert plan.retained_targets == ()
    assert plan.statements
    for statement, params in plan.statements:
        assert statement.startswith("DELETE FROM ")
        assert len(params) >= 2
        assert params[1] == TENANT_A
        assert "tenant_id = %s" in statement


# ---------------------------------------------------------------------------
# 2. SQL contract: the guards the decisions are compiled into
# ---------------------------------------------------------------------------


def test_control_schema_declares_the_tombstone_audit_table() -> None:
    schema = _schema_sql()

    assert "CREATE TABLE IF NOT EXISTS {{control_schema}}.tombstones" in schema
    assert "PRIMARY KEY (tenant_id, entity_type, entity_id)" in schema
    assert "source_version BIGINT NOT NULL CHECK (source_version >= 0)" in schema
    assert "tombstone_hash TEXT NOT NULL CHECK (length(tombstone_hash) = 64)" in schema
    assert "propagation_mode IN ('TOMBSTONE_PURGE', 'SINK_DELETE')" in schema
    assert "retained_targets TEXT[] NOT NULL DEFAULT '{}'" in schema
    assert "ix_data_plane_tombstones_entity" in schema
    assert "tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id)" in schema


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _ScriptedConnection:
    """A connection that answers by SQL fragment and records what it was asked."""

    def __init__(self, responses: list[tuple[str, _Cursor]]) -> None:
        self._responses = responses
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _ScriptedConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def transaction(self) -> _ScriptedConnection:
        return self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _Cursor:
        assert sql.count("%s") == len(params), sql
        self.statements.append((sql, params))
        for fragment, cursor in self._responses:
            if fragment in sql:
                return cursor
        return _Cursor([])

    def sql_containing(self, fragment: str) -> list[tuple[str, tuple[Any, ...]]]:
        return [entry for entry in self.statements if fragment in entry[0]]


def _store(connection: _ScriptedConnection) -> PsycopgCanonicalStore:
    store = object.__new__(PsycopgCanonicalStore)
    store._config = SimpleNamespace(
        control_schema=CONTROL_SCHEMA,
        raw_schema="fongniao_raw",
    )
    store._status_contract = None
    store._connect = lambda: connection
    return store


def _delete_event(
    *,
    tenant_id: UUID | None = TENANT_A,
    source_version: int | None = None,
    source_id: str = "campaign-1",
) -> DeleteEvent:
    return DeleteEvent(
        scope=DeleteScope(SourceKind.CAMPAIGN, source_id, tenant_id),
        source_version=source_version or _version(datetime(2026, 7, 22, tzinfo=UTC)),
        purged_at=datetime(2026, 7, 22, tzinfo=UTC),
        source_snapshot_id="00000000-0000-4000-8000-0000000000f1",
        tombstone_hash="d" * 64,
        run_id="00000000-0000-4000-8000-0000000000f2",
        context={"reason": "upstream_delete"},
    )


def test_sink_delete_emits_only_tenant_scoped_statements_and_a_version_guard() -> None:
    snapshot = UUID("00000000-0000-4000-8000-000000000201")
    store_id = UUID("00000000-0000-4000-8000-000000000202")
    connection = _ScriptedConnection(
        [
            (
                "FROM data_plane.canonical_lineage",
                _Cursor(
                    [
                        (TENANT_A, f"{CONTROL_SCHEMA}.domain_inputs", snapshot),
                        (TENANT_A, "core.stores", store_id),
                        (TENANT_B, f"{CONTROL_SCHEMA}.domain_inputs", snapshot),
                    ]
                ),
            ),
            ("FROM core.tenants", _Cursor([(1,)])),
            ("SELECT source_version, purged_at", _Cursor([])),
            ("DELETE FROM data_plane.domain_inputs", _Cursor([], rowcount=1)),
            ("INSERT INTO data_plane.tombstones", _Cursor([(7, 0, 1)])),
        ]
    )

    result = _store(connection).delete_record(_delete_event())

    assert result.outcome is DeleteOutcome.APPLIED
    assert result.purged_row_count == 1
    assert result.retained_targets == ("core.stores",)
    domain_deletes = connection.sql_containing("DELETE FROM data_plane.domain_inputs")
    assert len(domain_deletes) == 1, "the other tenant's lineage row must not be purged"
    assert domain_deletes[0][1] == (snapshot, TENANT_A)
    for statement, params in connection.sql_containing("DELETE FROM "):
        assert TENANT_A in params
        assert TENANT_B not in params
    upsert = connection.sql_containing("INSERT INTO data_plane.tombstones")[0][0]
    assert (
        "WHERE EXCLUDED.source_version >= data_plane.tombstones.source_version" in upsert
    )
    assert "replay_count = data_plane.tombstones.replay_count + 1" in upsert


def test_tombstone_only_mode_records_evidence_without_deleting_rows() -> None:
    snapshot = UUID("00000000-0000-4000-8000-000000000203")
    connection = _ScriptedConnection(
        [
            (
                "FROM data_plane.canonical_lineage",
                _Cursor([(TENANT_A, f"{CONTROL_SCHEMA}.domain_inputs", snapshot)]),
            ),
            ("FROM core.tenants", _Cursor([(1,)])),
            ("SELECT source_version, purged_at", _Cursor([])),
            ("INSERT INTO data_plane.tombstones", _Cursor([(7, 0, 0)])),
        ]
    )

    result = _store(connection).tombstone_record(_delete_event())

    assert result.outcome is DeleteOutcome.APPLIED
    assert connection.sql_containing("DELETE FROM ") == []
    assert result.purged_row_count == 0
    assert result.retained_targets == (f"{CONTROL_SCHEMA}.domain_inputs",)
    assert result.as_dict()["propagation_mode"] == DeletePropagationMode.TOMBSTONE_PURGE.value


def test_a_delete_naming_a_foreign_tenant_touches_nothing() -> None:
    snapshot = UUID("00000000-0000-4000-8000-000000000204")
    connection = _ScriptedConnection(
        [
            (
                "FROM data_plane.canonical_lineage",
                _Cursor([(TENANT_A, f"{CONTROL_SCHEMA}.domain_inputs", snapshot)]),
            ),
        ]
    )

    result = _store(connection).delete_record(_delete_event(tenant_id=TENANT_B))

    assert result.outcome is DeleteOutcome.REJECTED_TENANT_BOUNDARY
    assert result.rejected
    assert connection.sql_containing("DELETE FROM ") == []
    assert connection.sql_containing("INSERT INTO data_plane.tombstones") == []


def test_an_unknown_tenant_is_refused_before_any_write() -> None:
    connection = _ScriptedConnection(
        [
            ("FROM data_plane.canonical_lineage", _Cursor([])),
            ("FROM core.tenants", _Cursor([])),
        ]
    )

    result = _store(connection).delete_record(_delete_event())

    assert result.outcome is DeleteOutcome.REJECTED_UNRESOLVED_TENANT
    assert connection.sql_containing("DELETE FROM ") == []
    assert connection.sql_containing("INSERT INTO data_plane.tombstones") == []


def test_batch_projection_quarantines_a_record_a_newer_delete_already_removed() -> None:
    deleted_version = _version(datetime(2026, 7, 22, tzinfo=UTC))
    connection = _ScriptedConnection(
        [
            ("FROM core.tenants", _Cursor([(TENANT_A, UUID("00000000-0000-4000-8000-000000000001"))])),
            ("FROM data_plane.tombstones", _Cursor([("campaign-1", deleted_version)])),
        ]
    )
    envelope = envelope_for_document(
        SourceKind.CAMPAIGN,
        {
            "_id": "campaign-1",
            "merchant": "merchant-1",
            "offerName": "Stale offer",
            "updatedAt": "2026-07-20T00:00:00Z",
        },
        run_id="00000000-0000-4000-8000-0000000000f2",
        observed_at=OBSERVED_AT,
    )

    result = _store(connection).apply_batch(
        SourceKind.CAMPAIGN, [envelope], partition_key="2026-07-23"
    )

    assert result.valid_loaded == 0
    assert result.quarantine_reason_counts == {QuarantineReason.SOURCE_DELETED.value: 1}
    quarantine = connection.sql_containing("INSERT INTO data_plane.quarantined_records")
    assert len(quarantine) == 1
    assert QuarantineReason.SOURCE_DELETED.value in quarantine[0][1]
    assert connection.sql_containing("INSERT INTO data_plane.domain_inputs") == []


def test_reconcile_reports_sink_delete_drift() -> None:
    connection = _ScriptedConnection(
        [
            ("to_regclass", _Cursor([(None,)])),
            ("FROM data_plane.tombstones AS tomb", _Cursor([(2,)])),
        ]
    )
    empty = aggregate_checksum([])

    result = _store(connection).reconcile(
        "00000000-0000-4000-8000-0000000000f3", SourceKind.CAMPAIGN, 0, empty, empty
    )

    assert result.sink_delete_drift == 2
    # Drift is a reconciliation failure: an entity upstream deleted came back.
    assert not result.reconciled


# ---------------------------------------------------------------------------
# 3. End-to-end on a disposable PostgreSQL 16 server
# ---------------------------------------------------------------------------

# Faithful only in the keys sql/control_schema.sql references. The production
# canonical schema (infra/db/migrations) carries far more columns, constraints
# and PostGIS types that the bundled pgserver build cannot host.
_MINIMAL_CORE_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS core;
CREATE TABLE core.tenants (
    tenant_id UUID PRIMARY KEY,
    tenant_name TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE core.brands (
    brand_id UUID PRIMARY KEY,
    tenant_id UUID REFERENCES core.tenants(tenant_id),
    brand_code TEXT NOT NULL,
    brand_name TEXT NOT NULL,
    brand_type TEXT NOT NULL,
    brand_capture_group TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (tenant_id, brand_id)
);
CREATE TABLE core.stores (
    store_id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    brand_id UUID REFERENCES core.brands(brand_id),
    source_store_id TEXT
);
CREATE TABLE core.machines (
    machine_id UUID PRIMARY KEY,
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    source_machine_id TEXT
);
CREATE TABLE core.transactions (
    transaction_id UUID PRIMARY KEY,
    source_transaction_id TEXT,
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    machine_id UUID REFERENCES core.machines(machine_id),
    member_id UUID,
    event_time TIMESTAMPTZ,
    observation_time TIMESTAMPTZ,
    payment_time TIMESTAMPTZ,
    gross_amount NUMERIC,
    discount_amount NUMERIC,
    net_amount NUMERIC,
    currency TEXT,
    payment_method TEXT,
    transaction_status TEXT,
    refund_of_transaction_id UUID REFERENCES core.transactions(transaction_id),
    price_schedule_id UUID,
    promotion_id UUID,
    source_system TEXT,
    ingested_at TIMESTAMPTZ
);
CREATE TABLE core.machine_cycles (
    cycle_id UUID PRIMARY KEY,
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    machine_id UUID NOT NULL REFERENCES core.machines(machine_id),
    transaction_id UUID REFERENCES core.transactions(transaction_id),
    cycle_start_time TIMESTAMPTZ NOT NULL,
    cycle_end_time TIMESTAMPTZ NOT NULL
);
CREATE TABLE core.machine_status_events (
    status_event_id UUID PRIMARY KEY,
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    machine_id UUID NOT NULL REFERENCES core.machines(machine_id),
    event_time TIMESTAMPTZ NOT NULL
);
"""


@pytest.fixture(scope="session")
def _pg_admin_params():
    psycopg = pytest.importorskip(
        "psycopg", reason="delete propagation end-to-end needs the psycopg driver"
    )
    dsn = os.environ.get("INTAKE_TEST_DATABASE_URL")
    if dsn:
        admin = psycopg.conninfo.conninfo_to_dict(dsn)
        admin.setdefault("dbname", "postgres")
        try:
            psycopg.connect(autocommit=True, **admin).close()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"INTAKE_TEST_DATABASE_URL unreachable: {exc}")
        yield psycopg, admin
        return

    pgserver = pytest.importorskip(
        "pgserver",
        reason="No INTAKE_TEST_DATABASE_URL and pgserver (bundled PostgreSQL 16) unavailable",
    )
    data_dir = tempfile.mkdtemp(prefix="data-plane-delete-pg16-")
    server = pgserver.get_server(data_dir)
    try:
        host = re.search(r"host=([^&]+)", server.get_uri()).group(1)
        yield psycopg, {"host": host, "dbname": "postgres", "user": "postgres"}
    finally:
        # pgserver leaves its data directory behind and calls setsid(), so an
        # abandoned server outlives the run and pins this worktree against
        # reclaim. Clean up the paths this fixture does control.
        try:
            server.cleanup()
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)


@pytest.fixture
def live_store(_pg_admin_params):
    """A canonical store over a throwaway database with the real control DDL."""
    psycopg, admin = _pg_admin_params
    dbname = f"dp_delete_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(autocommit=True, **admin) as admin_connection:
        admin_connection.execute(f'CREATE DATABASE "{dbname}"')
    params = {**admin, "dbname": dbname}

    def connect():
        return psycopg.connect(**params)

    def build_store() -> PsycopgCanonicalStore:
        store = object.__new__(PsycopgCanonicalStore)
        store._config = SimpleNamespace(
            control_schema=CONTROL_SCHEMA,
            raw_schema="fongniao_raw",
        )
        store._status_contract = None
        store._connect = connect
        return store

    try:
        with connect() as connection:
            connection.execute(_MINIMAL_CORE_SCHEMA)
        build_store().install()
        yield SimpleNamespace(build=build_store, connect=connect, store=build_store())
    finally:
        with psycopg.connect(autocommit=True, **admin) as admin_connection:
            admin_connection.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')


def _merchant_document(source_id: str) -> dict[str, Any]:
    return {
        "_id": source_id,
        "companyName": f"Merchant {source_id}",
        "country": "TW",
        "currency": "TWD",
        "operation": "active",
        "createdAt": "2026-07-01T00:00:00Z",
    }


def _campaign_document(source_id: str, merchant: str, updated_at: datetime) -> dict[str, Any]:
    return {
        "_id": source_id,
        "merchant": merchant,
        "offerName": f"Offer {source_id}",
        "isActive": True,
        "startDatetime": "2026-07-20T00:00:00Z",
        "updatedAt": updated_at.isoformat().replace("+00:00", "Z"),
    }


def _land(store: PsycopgCanonicalStore, kind: SourceKind, document: dict[str, Any]):
    run_id = str(uuid.uuid4())
    store.begin_run(run_id, kind, "2026-07-23", None, OBSERVED_AT)
    envelope = envelope_for_document(kind, document, run_id=run_id, observed_at=OBSERVED_AT)
    return run_id, envelope, store.apply_batch(kind, [envelope], partition_key="2026-07-23")


def test_reconcile_mixed_replay_preserves_first_lineage_and_current_quarantine(live_store) -> None:
    store = live_store.store
    kind = SourceKind.MERCHANT
    old_run, old, _ = _land(store, kind, _merchant_document("replayed"))
    _, held, _ = _land(store, kind, _merchant_document("now-quarantined"))
    _land(store, kind, _merchant_document("unrelated"))
    run, fresh, _ = _land(store, kind, _merchant_document("fresh"))
    replay = replace(old, run_id=run)
    assert store.apply_batch(kind, [replay], partition_key="2026-07-23").valid_loaded == 1
    with live_store.connect() as conn:
        conn.execute("CREATE SCHEMA fongniao_raw")
        conn.execute("""CREATE TABLE fongniao_raw.raw_merchant (
            run_id text, source_kind text, source_id text, source_snapshot_id text, content_sha256 text
        )""")
        for row in (replay, fresh, held):
            conn.execute(
                "INSERT INTO fongniao_raw.raw_merchant VALUES (%s, %s, %s, %s, %s)",
                (run, kind.value, row.source_id, row.source_snapshot_id, row.content_sha256),
            )
        store._quarantine(
            conn,
            replace(held, run_id=run),
            partition_key="2026-07-23",
            reason_code="SOURCE_DELETED",
            reason_detail="held on replay",
        )

    keys = [f"{row.source_snapshot_id}:{row.content_sha256}" for row in (replay, fresh, held)]
    args = (run, kind, 3, aggregate_checksum(keys), aggregate_checksum(keys[:2]))
    result = store.reconcile(*args)
    assert result.reconciled and result.valid_loaded == 2 and result.quarantined_count == 1
    with live_store.connect() as conn:
        assert conn.execute(
            "SELECT DISTINCT run_id::text FROM data_plane.canonical_lineage "
            "WHERE source_snapshot_id = %s",
            (old.source_snapshot_id,),
        ).fetchall() == [(old_run,)]
        conn.execute(
            "DELETE FROM data_plane.canonical_lineage WHERE source_snapshot_id = %s",
            (old.source_snapshot_id,),
        )
    assert not store.reconcile(*args).reconciled  # raw alone is not canonical evidence


def _domain_input_rows(connect, source_id: str) -> list[tuple[Any, ...]]:
    with connect() as connection:
        query = sql.SQL(
            "SELECT tenant_id, source_id FROM {schema}.domain_inputs "
            "WHERE source_id = %s"
        ).format(schema=sql.Identifier(CONTROL_SCHEMA))
        return connection.execute(
            query,
            (source_id,),
        ).fetchall()


def _domain_input_snapshots(connect, source_id: str) -> set[str]:
    """Every landed snapshot of one identity: domain_inputs keeps one row each."""
    with connect() as connection:
        query = sql.SQL(
            "SELECT source_snapshot_id FROM {schema}.domain_inputs WHERE source_id = %s"
        ).format(schema=sql.Identifier(CONTROL_SCHEMA))
        return {str(row[0]) for row in connection.execute(query, (source_id,)).fetchall()}


def _seed_two_tenants(live_store) -> tuple[UUID, UUID]:
    store = live_store.store
    for merchant in ("merchant-a", "merchant-b"):
        _, _, result = _land(store, SourceKind.MERCHANT, _merchant_document(merchant))
        assert result.valid_loaded == 1, result.quarantine_reason_counts
    _, _, campaign_a = _land(
        store,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-a", "merchant-a", datetime(2026, 7, 21, tzinfo=UTC)),
    )
    _, _, campaign_b = _land(
        store,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-b", "merchant-b", datetime(2026, 7, 21, tzinfo=UTC)),
    )
    assert campaign_a.valid_loaded == 1, campaign_a.quarantine_reason_counts
    assert campaign_b.valid_loaded == 1, campaign_b.quarantine_reason_counts
    from apps.data_platform.identifiers import tenant_id_for_merchant

    return tenant_id_for_merchant("merchant-a"), tenant_id_for_merchant("merchant-b")


def _event_for(
    tenant_id: UUID | None,
    source_id: str,
    moment: datetime,
    run_id: str,
) -> DeleteEvent:
    return DeleteEvent(
        scope=DeleteScope(SourceKind.CAMPAIGN, source_id, tenant_id),
        source_version=_version(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash=f"{abs(hash((source_id, moment))):064x}"[:64],
        run_id=run_id,
        context={"reason": "upstream_delete", "source_id": source_id},
    )


@pytest.mark.requires_live_env
def test_sink_delete_removes_only_the_owning_tenants_rows(live_store) -> None:
    tenant_a, tenant_b = _seed_two_tenants(live_store)
    store = live_store.store
    run_id = str(uuid.uuid4())
    store.begin_run(run_id, SourceKind.CAMPAIGN, "2026-07-23", None, OBSERVED_AT)

    foreign = store.delete_record(
        _event_for(tenant_b, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), run_id)
    )
    assert foreign.outcome is DeleteOutcome.REJECTED_TENANT_BOUNDARY
    assert _domain_input_rows(live_store.connect, "campaign-a")

    applied = store.delete_record(
        _event_for(tenant_a, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), run_id)
    )

    assert applied.outcome is DeleteOutcome.APPLIED
    assert applied.purged_row_count == 1
    assert _domain_input_rows(live_store.connect, "campaign-a") == []
    # The other tenant's identically-shaped record is untouched.
    assert len(_domain_input_rows(live_store.connect, "campaign-b")) == 1
    tombstones = live_store.connect().execute(
        sql.SQL("SELECT entity_id FROM {schema}.tombstones").format(
            schema=sql.Identifier(CONTROL_SCHEMA)
        )
    ).fetchall()
    assert [row[0] for row in tombstones] == ["campaign-a"]


@pytest.mark.requires_live_env
def test_replay_and_a_late_older_delete_converge_on_one_state(live_store) -> None:
    tenant_a, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run_id = str(uuid.uuid4())
    store.begin_run(run_id, SourceKind.CAMPAIGN, "2026-07-23", None, OBSERVED_AT)
    winning = datetime(2026, 7, 22, tzinfo=UTC)

    first = store.delete_record(_event_for(tenant_a, "campaign-a", winning, run_id))
    replay = store.delete_record(_event_for(tenant_a, "campaign-a", winning, run_id))
    late = store.delete_record(
        _event_for(tenant_a, "campaign-a", winning - timedelta(days=1), run_id)
    )
    absent = store.delete_record(
        _event_for(tenant_a, "campaign-never-landed", winning, run_id)
    )

    assert first.outcome is DeleteOutcome.APPLIED
    assert replay.outcome is DeleteOutcome.REPLAYED
    assert late.outcome is DeleteOutcome.STALE_IGNORED
    assert absent.outcome is DeleteOutcome.ABSENT_TOMBSTONED
    tombstone = store.get_tombstone(tenant_a, SourceKind.CAMPAIGN, "campaign-a")
    assert tombstone is not None
    assert tombstone.source_version == _version(winning)
    assert tombstone.replay_count == 1
    assert tombstone.purged_row_count == 1, "a replay must not double-count a purge"
    assert _domain_input_rows(live_store.connect, "campaign-a") == []


@pytest.mark.requires_live_env
def test_an_older_upsert_after_a_delete_is_quarantined_not_resurrected(live_store) -> None:
    tenant_a, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run_id = str(uuid.uuid4())
    store.begin_run(run_id, SourceKind.CAMPAIGN, "2026-07-23", None, OBSERVED_AT)
    store.delete_record(
        _event_for(tenant_a, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), run_id)
    )

    # A fresh store instance stands in for a restart: nothing is carried in
    # memory, so the guard has to come back off disk.
    restarted = live_store.build()
    assert restarted.get_tombstone(tenant_a, SourceKind.CAMPAIGN, "campaign-a") is not None

    _, _, stale = _land(
        restarted,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-a", "merchant-a", datetime(2026, 7, 21, tzinfo=UTC)),
    )
    assert stale.quarantine_reason_counts == {QuarantineReason.SOURCE_DELETED.value: 1}
    assert _domain_input_rows(live_store.connect, "campaign-a") == []

    _, _, newer = _land(
        restarted,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-a", "merchant-a", datetime(2026, 7, 23, tzinfo=UTC)),
    )
    # A genuinely newer source version is a legitimate re-creation upstream and
    # is allowed through; only stale and unordered records are blocked.
    assert newer.valid_loaded == 1, newer.quarantine_reason_counts
    assert len(_domain_input_rows(live_store.connect, "campaign-a")) == 1


@pytest.mark.requires_live_env
def test_reconcile_flags_a_reprojection_that_bypassed_the_delete_guard(live_store) -> None:
    tenant_a, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run_id = str(uuid.uuid4())
    store.begin_run(run_id, SourceKind.CAMPAIGN, "2026-07-23", None, OBSERVED_AT)
    store.delete_record(
        _event_for(tenant_a, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), run_id)
    )
    empty = aggregate_checksum([])

    clean = store.reconcile(run_id, SourceKind.CAMPAIGN, 0, empty, empty)

    # Simulate a writer that landed the entity again without consulting the
    # tombstone; the drift detector must not depend on that writer cooperating.
    with live_store.connect() as connection:
        query = sql.SQL(
            """
            INSERT INTO {schema}.canonical_lineage (
                source_snapshot_id, source_kind, source_id, content_sha256,
                run_id, tenant_id, canonical_table, canonical_id, projected_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP + interval '1 hour')
            """
        ).format(schema=sql.Identifier(CONTROL_SCHEMA))
        connection.execute(
            query,
            (
                str(uuid.uuid4()),
                SourceKind.CAMPAIGN.value,
                "campaign-a",
                "e" * 64,
                run_id,
                tenant_a,
                f"{CONTROL_SCHEMA}.domain_inputs",
                str(uuid.uuid4()),
            ),
        )

    drifted = store.reconcile(run_id, SourceKind.CAMPAIGN, 0, empty, empty)

    assert clean.sink_delete_drift == 0
    assert drifted.sink_delete_drift == 1
    assert not drifted.reconciled


def _begin_helper(store: PsycopgCanonicalStore, kind: SourceKind = SourceKind.CAMPAIGN) -> str:
    run = str(uuid.uuid4())
    store.begin_run(run, kind, "2026-07-23", None, OBSERVED_AT)
    return run


def _recreate_helper(live_store: Any) -> tuple[PsycopgCanonicalStore, DeleteEvent]:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run = _begin_helper(store)
    event = _event_for(tenant, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), run)
    store.delete_record(event)
    _, _, result = _land(
        store,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-a", "merchant-a", datetime(2026, 7, 23, tzinfo=UTC)),
    )
    assert result.valid_loaded == 1
    return store, event


@pytest.mark.requires_live_env
def test_replayed_delete_preserves_newer_recreation(live_store: Any) -> None:
    store, event = _recreate_helper(live_store)
    store.delete_record(event)
    assert len(_domain_input_rows(live_store.connect, "campaign-a")) == 1


@pytest.mark.requires_live_env
def test_tenant_a_absent_tombstone_does_not_block_tenant_b(live_store: Any) -> None:
    tenant_a, _ = _seed_two_tenants(live_store)
    store = live_store.store
    event = _event_for(tenant_a, "same-source-id", datetime(2026, 7, 22, tzinfo=UTC), _begin_helper(store))
    store.delete_record(event)
    _, _, result = _land(
        store,
        SourceKind.CAMPAIGN,
        _campaign_document("same-source-id", "merchant-b", datetime(2026, 7, 21, tzinfo=UTC)),
    )
    assert result.valid_loaded == 1, result.quarantine_reason_counts


@pytest.mark.requires_live_env
def test_legitimate_recreation_is_not_delete_drift(live_store: Any) -> None:
    store, _ = _recreate_helper(live_store)
    empty = aggregate_checksum([])
    result = store.reconcile(_begin_helper(store), SourceKind.CAMPAIGN, 0, empty, empty)
    assert result.sink_delete_drift == 0
    assert result.reconciled


@pytest.mark.requires_live_env
def test_delete_committed_after_projection_opens_blocks_stale_upsert(
    live_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    event = _event_for(tenant, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), _begin_helper(store))
    original = store._project_one

    def interleave_delete(
        connection: Any, lookup: Any, source_kind: SourceKind, envelope: Any
    ) -> None:
        # Commit the delete on a second connection once this envelope's
        # transaction is already open. A guard that consulted tombstones
        # before the transaction started would never observe it.
        live_store.build().delete_record(event)
        original(connection, lookup, source_kind, envelope)

    monkeypatch.setattr(store, "_project_one", interleave_delete)
    _, _, result = _land(
        store,
        SourceKind.CAMPAIGN,
        _campaign_document("campaign-a", "merchant-a", datetime(2026, 7, 21, 1, tzinfo=UTC)),
    )
    assert result.valid_loaded == 0
    assert _domain_input_rows(live_store.connect, "campaign-a") == []


@pytest.mark.requires_live_env
def test_transaction_delete_handles_existing_authority_reference(live_store: Any) -> None:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run = _begin_helper(store, SourceKind.ORDERS)
    store_id, txn_id, snapshot = (uuid.uuid4() for _ in range(3))
    with live_store.connect() as conn:
        conn.execute("INSERT INTO core.stores (store_id, tenant_id) VALUES (%s, %s)", (store_id, tenant))
        conn.execute("INSERT INTO core.transactions (transaction_id, store_id) VALUES (%s, %s)", (txn_id, store_id))
        conn.execute(
            "INSERT INTO data_plane.transaction_authority (transaction_id, source_kind, authority_rank, source_snapshot_id) "
            "VALUES (%s, 'orders', 1, %s)",
            (txn_id, snapshot),
        )
        conn.execute(
            "INSERT INTO data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, content_sha256, run_id, tenant_id, canonical_table, canonical_id) "
            "VALUES (%s, 'orders', 'order-1', %s, %s, %s, 'core.transactions', %s)",
            (snapshot, "a" * 64, run, tenant, txn_id),
        )
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    result = store.delete_record(
        DeleteEvent(
            scope=DeleteScope(SourceKind.ORDERS, "order-1", tenant),
            source_version=version_from_timestamp(moment),
            purged_at=moment,
            source_snapshot_id=str(uuid.uuid4()),
            tombstone_hash="d" * 64,
            run_id=run,
        )
    )
    assert not result.rejected
    with live_store.connect() as conn:
        assert conn.execute("SELECT 1 FROM core.transactions WHERE transaction_id = %s", (txn_id,)).fetchone() is None


@pytest.mark.requires_live_env
@pytest.mark.parametrize("upsert_day, survives", [(21, False), (23, True)])
def test_a_delete_and_an_upsert_are_serialised_by_the_database(
    live_store: Any, monkeypatch: pytest.MonkeyPatch, upsert_day: int, survives: bool
) -> None:
    """A delete committing mid-upsert must still decide against what landed.

    This is the interleaving a re-read cannot fix. The writer is held *after*
    its real tombstone guard has already read and passed, which is exactly the
    moment at which the guard's answer is about to go stale. If the two paths
    are only ordered by luck, the delete commits into that window and the older
    upsert lands behind it; the entity is resurrected.

    The probe therefore asserts on the database's own view: the deleter must be
    observed waiting on a lock in ``pg_stat_activity``, not merely observed
    finishing late. A test that accepted "the delete happened to run second"
    would pass on timing alone.

    Both directions matter, and they are the same code path:

    * an older upsert (v21) behind a newer delete (v22) must not survive, and
    * a newer upsert (v23) ahead of an older delete (v22) must survive, because
      a delete that removed it would be regressing the sink to an older state.
    """
    tenant, _ = _seed_two_tenants(live_store)
    writer = live_store.store
    deleter = live_store.build()
    event = _event_for(
        tenant, "campaign-a", datetime(2026, 7, 22, tzinfo=UTC), _begin_helper(writer)
    )
    guard_passed, release_writer, delete_connected = Event(), Event(), Event()
    original_guard = writer._guard_deleted
    original_connect = deleter._connect
    delete_pid: list[int] = []

    def held_guard(connection: Any, tenant_id: UUID, kind: SourceKind, envelope: Any) -> None:
        # Hold the writer open with its guard already satisfied and its
        # transaction still uncommitted.
        original_guard(connection, tenant_id, kind, envelope)
        guard_passed.set()
        assert release_writer.wait(10), "test cleanup failed to release the writer"

    def recorded_connect() -> Any:
        connection = original_connect()
        delete_pid.append(connection.info.backend_pid)
        delete_connected.set()
        return connection

    monkeypatch.setattr(writer, "_guard_deleted", held_guard)
    monkeypatch.setattr(deleter, "_connect", recorded_connect)
    with ThreadPoolExecutor(max_workers=2) as executor:
        upsert = executor.submit(
            _land,
            writer,
            SourceKind.CAMPAIGN,
            _campaign_document(
                "campaign-a", "merchant-a", datetime(2026, 7, upsert_day, 1, tzinfo=UTC)
            ),
        )
        try:
            assert guard_passed.wait(5), "the writer never reached its tombstone guard"
            deletion = executor.submit(deleter.delete_record, event)
            assert delete_connected.wait(5), "the deleter never opened a connection"
            observed = None
            deadline = time.monotonic() + 5
            with live_store.connect() as observer:
                observer.autocommit = True
                while time.monotonic() < deadline:
                    if deletion.done():
                        observed = "delete_finished_without_waiting"
                        break
                    waiting = observer.execute(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                        (delete_pid[0],),
                    ).fetchone()
                    if waiting and waiting[0] == "Lock":
                        observed = "delete_waiting_on_database_lock"
                        break
                    time.sleep(0.02)
            assert observed == "delete_waiting_on_database_lock", (
                f"the delete was not serialised against the open upsert: {observed}"
            )
        finally:
            release_writer.set()
        _, envelope, landed = upsert.result(timeout=10)
        result = deletion.result(timeout=10)

    assert landed.valid_loaded == 1, landed.quarantine_reason_counts
    rows = _domain_input_rows(live_store.connect, "campaign-a")
    landed_snapshots = _domain_input_snapshots(live_store.connect, "campaign-a")
    if survives:
        # The delete read the newer version back from lineage inside the
        # coordination, so it refused rather than regressing the sink.
        assert result.outcome is DeleteOutcome.STALE_IGNORED
        assert envelope.source_snapshot_id in landed_snapshots
    else:
        assert result.outcome is DeleteOutcome.APPLIED
        # domain_inputs keeps one row per landed snapshot, so "not resurrected"
        # means every snapshot of this identity is gone, not just the last one.
        assert rows == []


@pytest.mark.requires_live_env
def test_stale_transaction_delete_does_not_purge_authoritative_orders(live_store: Any) -> None:
    """A delete from a lower-authority source (e.g. transaction/trade) must not purge authoritative orders."""
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    run_orders = _begin_helper(store, SourceKind.ORDERS)
    run_txn = _begin_helper(store, SourceKind.TRANSACTION)
    store_id, txn_id, snapshot_orders, snapshot_txn = (uuid.uuid4() for _ in range(4))
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id) VALUES (%s, %s)",
            (store_id, tenant),
        )
        conn.execute(
            "INSERT INTO core.transactions (transaction_id, store_id) VALUES (%s, %s)",
            (txn_id, store_id),
        )
        conn.execute(
            "INSERT INTO data_plane.transaction_authority (transaction_id, source_kind, authority_rank, source_snapshot_id) "
            "VALUES (%s, 'orders', 1, %s)",
            (txn_id, snapshot_orders),
        )
        conn.execute(
            "INSERT INTO data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, content_sha256, run_id, tenant_id, canonical_table, canonical_id, source_version) "
            "VALUES (%s, 'orders', 'shared-txn-1', %s, %s, %s, 'core.transactions', %s, 100)",
            (snapshot_orders, "a" * 64, run_orders, tenant, txn_id),
        )
        conn.execute(
            "INSERT INTO data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, content_sha256, run_id, tenant_id, canonical_table, canonical_id, source_version) "
            "VALUES (%s, 'transaction', 'shared-txn-1', %s, %s, %s, 'core.transactions', %s, 90)",
            (snapshot_txn, "b" * 64, run_txn, tenant, txn_id),
        )

    moment = datetime(2026, 7, 22, tzinfo=UTC)
    # Stale delete from lower authority source_kind = TRANSACTION (rank 2)
    stale_result = store.delete_record(
        DeleteEvent(
            scope=DeleteScope(SourceKind.TRANSACTION, "shared-txn-1", tenant),
            source_version=version_from_timestamp(moment),
            purged_at=moment,
            source_snapshot_id=str(uuid.uuid4()),
            tombstone_hash="t" * 64,
            run_id=run_txn,
        )
    )
    assert not stale_result.rejected
    assert stale_result.purged_row_count == 0
    assert "core.transactions" in stale_result.retained_targets

    # Ensure transaction and authority are intact and still point to orders (rank 1)
    with live_store.connect() as conn:
        txn_row = conn.execute(
            "SELECT transaction_id FROM core.transactions WHERE transaction_id = %s",
            (txn_id,),
        ).fetchone()
        assert txn_row is not None
        auth_row = conn.execute(
            "SELECT source_kind, authority_rank FROM data_plane.transaction_authority WHERE transaction_id = %s",
            (txn_id,),
        ).fetchone()
        assert auth_row == ("orders", 1)

    # Now authoritative delete from SourceKind.ORDERS (rank 1)
    orders_result = store.delete_record(
        DeleteEvent(
            scope=DeleteScope(SourceKind.ORDERS, "shared-txn-1", tenant),
            source_version=version_from_timestamp(moment),
            purged_at=moment,
            source_snapshot_id=str(uuid.uuid4()),
            tombstone_hash="o" * 64,
            run_id=run_orders,
        )
    )
    assert not orders_result.rejected
    with live_store.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM core.transactions WHERE transaction_id = %s",
            (txn_id,),
        ).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s",
            (txn_id,),
        ).fetchone() is None


@pytest.mark.requires_live_env
def test_retained_targets_preserved_across_replay_and_restart(live_store: Any) -> None:
    """Retained targets like core.brands/core.tenants must be preserved across replay and restart."""
    store = live_store.store
    # Land a merchant
    _, _, landed = _land(store, SourceKind.MERCHANT, _merchant_document("merchant-retained-test"))
    assert landed.valid_loaded == 1

    from apps.data_platform.identifiers import tenant_id_for_merchant
    tenant_id = tenant_id_for_merchant("merchant-retained-test")
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    run_id = _begin_helper(store, SourceKind.MERCHANT)

    # First delete
    first_event = DeleteEvent(
        scope=DeleteScope(SourceKind.MERCHANT, "merchant-retained-test", tenant_id),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="m" * 64,
        run_id=run_id,
    )
    result = store.delete_record(first_event)
    assert result.outcome is DeleteOutcome.APPLIED
    assert set(result.retained_targets) == {"core.brands", "core.tenants"}

    tombstone = store.get_tombstone(tenant_id, SourceKind.MERCHANT, "merchant-retained-test")
    assert tombstone is not None
    assert set(tombstone.retained_targets) == {"core.brands", "core.tenants"}

    # Idempotent replay
    replay_event = DeleteEvent(
        scope=DeleteScope(SourceKind.MERCHANT, "merchant-retained-test", tenant_id),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="m" * 64,
        run_id=run_id,
    )
    replay_result = store.delete_record(replay_event)
    assert replay_result.outcome is DeleteOutcome.REPLAYED
    assert set(replay_result.retained_targets) == {"core.brands", "core.tenants"}

    tombstone_after_replay = store.get_tombstone(
        tenant_id, SourceKind.MERCHANT, "merchant-retained-test"
    )
    assert tombstone_after_replay is not None
    assert set(tombstone_after_replay.retained_targets) == {"core.brands", "core.tenants"}

    # Simulate restart by instantiating a fresh PsycopgCanonicalStore
    fresh_store = live_store.build()
    restarted_tombstone = fresh_store.get_tombstone(
        tenant_id, SourceKind.MERCHANT, "merchant-retained-test"
    )
    assert restarted_tombstone is not None
    assert set(restarted_tombstone.retained_targets) == {"core.brands", "core.tenants"}

    # Replay on fresh store (even without explicit tenant_id in scope)
    replay_fresh_event = DeleteEvent(
        scope=DeleteScope(SourceKind.MERCHANT, "merchant-retained-test", None),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="m" * 64,
        run_id=run_id,
    )
    replay_fresh_result = fresh_store.delete_record(replay_fresh_event)
    assert replay_fresh_result.outcome is DeleteOutcome.REPLAYED
    assert set(replay_fresh_result.retained_targets) == {"core.brands", "core.tenants"}

    final_tombstone = fresh_store.get_tombstone(
        tenant_id, SourceKind.MERCHANT, "merchant-retained-test"
    )
    assert final_tombstone is not None
    assert set(final_tombstone.retained_targets) == {"core.brands", "core.tenants"}


@pytest.mark.requires_live_env
@pytest.mark.parametrize("newer_kind", [SourceKind.TRANSACTION, SourceKind.ORDERS])
def test_shared_transaction_current_authority_and_audit(
    live_store: Any, newer_kind: SourceKind
) -> None:
    """A delete of an older transaction must not remove a newer or higher-rank shared authority, and must record retained audit."""
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    place = store_id_for_place("place-a")
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) VALUES (%s, %s, %s, %s)",
            (place, tenant, brand_id_for_merchant("merchant-a"), "place-a"),
        )
        conn.execute("""
            ALTER TABLE core.transactions
                ADD COLUMN IF NOT EXISTS source_transaction_id TEXT,
                ADD COLUMN IF NOT EXISTS member_id UUID,
                ADD COLUMN IF NOT EXISTS event_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS observation_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS payment_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS gross_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS discount_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS net_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS currency TEXT,
                ADD COLUMN IF NOT EXISTS payment_method TEXT,
                ADD COLUMN IF NOT EXISTS transaction_status TEXT,
                ADD COLUMN IF NOT EXISTS refund_of_transaction_id UUID,
                ADD COLUMN IF NOT EXISTS price_schedule_id UUID,
                ADD COLUMN IF NOT EXISTS promotion_id UUID,
                ADD COLUMN IF NOT EXISTS source_system TEXT,
                ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ
        """)
    base = {
        "orderId": "shared-order-1", "merchant": "merchant-a", "place": "place-a",
        "amount": 100, "currency": "TWD",
    }
    _, old, result = _land(store, SourceKind.TRANSACTION, {
        **base, "_id": "mongo-transaction-row", "transactionId": "gateway-transaction-1", "amountPaid": 100,
        "payGateway": "card", "status": "succeeded",
        "createdAt": "2026-07-21T00:00:00Z", "updatedAt": "2026-07-21T00:00:00Z",
    })
    assert result.valid_loaded == 1, result.quarantine_reason_counts
    _, newer, result = _land(store, newer_kind, {
        **base, "_id": "mongo-newer-row", "state": "TRADE_SUCCESS",
        "transactionId": "gateway-transaction-2", "amountPaid": 100,
        "payGateway": "card", "status": "succeeded",
        "payment": {"payGateway": "card"},
        "createdAt": "2026-07-23T00:00:00Z", "updatedAt": "2026-07-23T00:00:00Z",
    })
    assert result.valid_loaded == 1, result.quarantine_reason_counts
    canonical_id = transaction_id_for_source("shared-order-1")
    with live_store.connect() as conn:
        authority = conn.execute(
            "SELECT source_kind, source_snapshot_id FROM data_plane.transaction_authority WHERE transaction_id = %s",
            (canonical_id,),
        ).fetchone()
        assert authority == (newer_kind.value, UUID(newer.source_snapshot_id))
        before = conn.execute("SELECT COUNT(*) FROM core.transactions WHERE transaction_id = %s", (canonical_id,)).fetchone()[0]
        assert before == 1
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    result = store.delete_record(DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, old.source_id, tenant),
        source_version=version_from_timestamp(moment), purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()), tombstone_hash="d" * 64,
        run_id=_begin_helper(store, SourceKind.TRANSACTION),
    ))
    with live_store.connect() as conn:
        remaining = conn.execute("SELECT transaction_id FROM core.transactions WHERE transaction_id = %s", (canonical_id,)).fetchone()
        remaining_authority = conn.execute("SELECT source_kind FROM data_plane.transaction_authority WHERE transaction_id = %s", (canonical_id,)).fetchone()
        order_lineage = conn.execute("SELECT COUNT(*) FROM data_plane.canonical_lineage WHERE source_snapshot_id = %s", (newer.source_snapshot_id,)).fetchone()[0]
    assert remaining is not None and remaining_authority == (newer_kind.value,), (
        f"v22 delete of old TRANSACTION erased v23 {newer_kind.value}: outcome={result.outcome}, "
        f"purged={result.purged_row_count}, row={remaining}, authority={remaining_authority}, "
        f"dangling_order_lineage={order_lineage}"
    )

    tombstone = live_store.build().get_tombstone(tenant, SourceKind.TRANSACTION, old.source_id)
    assert tombstone is not None
    assert "core.transactions" in result.retained_targets and "core.transactions" in tombstone.retained_targets, (
        f"protected transaction remains but audit omits it: result={result.as_dict()}, "
        f"readback_retained={tombstone.retained_targets}"
    )


@pytest.mark.requires_live_env
def test_shared_transaction_same_rank_different_source_id_interleaving(
    live_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete of an older same-rank transaction must coordinate on canonical target and not erase a concurrent newer transaction."""
    tenant, _ = _seed_two_tenants(live_store)
    writer = live_store.store
    deleter = live_store.build()
    place = store_id_for_place("place-interleave")
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) VALUES (%s, %s, %s, %s)",
            (place, tenant, brand_id_for_merchant("merchant-a"), "place-interleave"),
        )
        conn.execute("""
            ALTER TABLE core.transactions
                ADD COLUMN IF NOT EXISTS source_transaction_id TEXT,
                ADD COLUMN IF NOT EXISTS member_id UUID,
                ADD COLUMN IF NOT EXISTS event_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS observation_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS payment_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS gross_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS discount_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS net_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS currency TEXT,
                ADD COLUMN IF NOT EXISTS payment_method TEXT,
                ADD COLUMN IF NOT EXISTS transaction_status TEXT,
                ADD COLUMN IF NOT EXISTS refund_of_transaction_id UUID,
                ADD COLUMN IF NOT EXISTS price_schedule_id UUID,
                ADD COLUMN IF NOT EXISTS promotion_id UUID,
                ADD COLUMN IF NOT EXISTS source_system TEXT,
                ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ
        """)
    base = {
        "orderId": "shared-order-interleave", "merchant": "merchant-a", "place": "place-interleave",
        "amount": 100, "currency": "TWD",
    }
    _, old_txn, res1 = _land(writer, SourceKind.TRANSACTION, {
        **base, "_id": "mongo-txn-1", "transactionId": "gateway-txn-1", "amountPaid": 100,
        "payGateway": "card", "status": "succeeded",
        "createdAt": "2026-07-21T00:00:00Z", "updatedAt": "2026-07-21T00:00:00Z",
    })
    assert res1.valid_loaded == 1

    canonical_id = transaction_id_for_source("shared-order-interleave")
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    del_run = _begin_helper(deleter, SourceKind.TRANSACTION)
    delete_event = DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, old_txn.source_id, tenant),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="d" * 64,
        run_id=del_run,
    )

    guard_passed, release_writer, delete_connected = Event(), Event(), Event()
    original_guard = writer._guard_deleted
    original_connect = deleter._connect
    delete_pid: list[int] = []

    def held_guard(connection: Any, tenant_id: UUID, kind: SourceKind, envelope: Any, canonical_targets: Any = ()) -> None:
        original_guard(connection, tenant_id, kind, envelope, canonical_targets=canonical_targets)
        guard_passed.set()
        assert release_writer.wait(10), "test cleanup failed to release writer"

    def recorded_connect() -> Any:
        connection = original_connect()
        delete_pid.append(connection.info.backend_pid)
        delete_connected.set()
        return connection

    monkeypatch.setattr(writer, "_guard_deleted", held_guard)
    monkeypatch.setattr(deleter, "_connect", recorded_connect)

    with ThreadPoolExecutor(max_workers=2) as executor:
        upsert = executor.submit(
            _land,
            writer,
            SourceKind.TRANSACTION,
            {
                **base, "_id": "mongo-txn-2", "transactionId": "gateway-txn-2", "amountPaid": 100,
                "payGateway": "card", "status": "succeeded",
                "createdAt": "2026-07-23T00:00:00Z", "updatedAt": "2026-07-23T00:00:00Z",
            },
        )
        try:
            assert guard_passed.wait(5), "writer never reached guard"
            deletion = executor.submit(deleter.delete_record, delete_event)
            assert delete_connected.wait(5), "deleter never opened connection"
            observed = None
            deadline = time.monotonic() + 5
            with live_store.connect() as observer:
                observer.autocommit = True
                while time.monotonic() < deadline:
                    if deletion.done():
                        observed = "delete_finished"
                        break
                    waiting = observer.execute(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                        (delete_pid[0],),
                    ).fetchone()
                    if waiting and waiting[0] == "Lock":
                        observed = "delete_waiting_on_database_lock"
                        break
                    time.sleep(0.02)
            assert observed, "deleter neither finished nor waited on database lock"
        finally:
            release_writer.set()
        _, newer_txn, up_res = upsert.result(timeout=10)
        del_res = deletion.result(timeout=10)

    assert up_res.valid_loaded == 1
    assert "core.transactions" in del_res.retained_targets
    with live_store.connect() as conn:
        row = conn.execute("SELECT transaction_id FROM core.transactions WHERE transaction_id = %s", (canonical_id,)).fetchone()
        assert row is not None
        auth = conn.execute("SELECT source_kind, source_snapshot_id FROM data_plane.transaction_authority WHERE transaction_id = %s", (canonical_id,)).fetchone()
        assert auth == ("transaction", UUID(newer_txn.source_snapshot_id))


@pytest.mark.requires_live_env
@pytest.mark.parametrize("upsert_day, survives", [(21, False), (23, True)])
def test_delete_first_mid_lock_serialises_upsert_without_deadlock(
    live_store: Any, monkeypatch: pytest.MonkeyPatch, upsert_day: int, survives: bool
) -> None:
    """Delete starts first and acquires locks; concurrent upsert waits on Level 1 scope lock without deadlock.

    When scope lock key exceeds canonical lock key numerically (e.g. TRANSACTION gateway-txn-1
    mapping to shared-order-1), a non-hierarchical lock acquisition would allow upsert to take
    canonical target lock and then wait on scope lock while delete held scope lock and waited on
    canonical lock, causing DeadlockDetected in PostgreSQL.

    With the strict Level 1 (Scope) -> Level 2 (Canonical) hierarchy, upsert blocks on Level 1
    scope lock before taking canonical lock, preventing the deadlock cycle.
    """
    tenant, _ = _seed_two_tenants(live_store)
    writer = live_store.store
    deleter = live_store.build()
    original_connect = live_store.connect

    def bounded_connect():
        connection = original_connect()
        connection.execute("SET statement_timeout = '8s'")
        connection.commit()
        return connection

    monkeypatch.setattr(writer, "_connect", bounded_connect)
    monkeypatch.setattr(deleter, "_connect", bounded_connect)

    place = store_id_for_place("place-del-first")
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) VALUES (%s, %s, %s, %s)",
            (place, tenant, brand_id_for_merchant("merchant-a"), "place-del-first"),
        )
        conn.execute("""
            ALTER TABLE core.transactions
                ADD COLUMN IF NOT EXISTS source_transaction_id TEXT,
                ADD COLUMN IF NOT EXISTS member_id UUID,
                ADD COLUMN IF NOT EXISTS event_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS observation_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS payment_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS gross_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS discount_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS net_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS currency TEXT,
                ADD COLUMN IF NOT EXISTS payment_method TEXT,
                ADD COLUMN IF NOT EXISTS transaction_status TEXT,
                ADD COLUMN IF NOT EXISTS refund_of_transaction_id UUID,
                ADD COLUMN IF NOT EXISTS price_schedule_id UUID,
                ADD COLUMN IF NOT EXISTS promotion_id UUID,
                ADD COLUMN IF NOT EXISTS source_system TEXT,
                ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ
        """)

    base = {
        "orderId": "shared-order-del-first", "merchant": "merchant-a", "place": "place-del-first",
        "amount": 100, "amountPaid": 100, "currency": "TWD",
        "payGateway": "card", "status": "succeeded",
    }
    _, seed_envelope, seed_landed = _land(
        writer,
        SourceKind.TRANSACTION,
        {
            **base, "_id": "mongo-txn-seed", "transactionId": "gateway-txn-1",
            "createdAt": "2026-07-20T00:00:00Z", "updatedAt": "2026-07-20T00:00:00Z",
        },
    )
    assert seed_landed.valid_loaded == 1

    canonical_target = transaction_id_for_source("shared-order-del-first")
    scope_key = scope_lock_key(tenant, SourceKind.TRANSACTION, seed_envelope.source_id)
    canonical_key = canonical_lock_key(tenant, "core.transactions", canonical_target)
    assert canonical_key < scope_key

    moment = datetime(2026, 7, 22, tzinfo=UTC)
    del_run = _begin_helper(deleter, SourceKind.TRANSACTION)
    delete_event = DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, seed_envelope.source_id, tenant),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="d" * 64,
        run_id=del_run,
    )

    delete_held_mid_lock = Event()
    release_deleter = Event()
    upsert_connected = Event()
    upsert_pid: list[int] = []

    original_deleter_lock_keys = deleter._lock_keys
    original_writer_connect = writer._connect

    def held_deleter_lock_keys(connection: Any, keys: Iterable[int]) -> None:
        original_deleter_lock_keys(connection, keys)
        if scope_key in list(keys):
            delete_held_mid_lock.set()
            assert release_deleter.wait(10), "test cleanup failed to release deleter"

    def recorded_writer_connect() -> Any:
        conn = original_writer_connect()
        upsert_pid.append(conn.info.backend_pid)
        upsert_connected.set()
        return conn

    monkeypatch.setattr(deleter, "_lock_keys", held_deleter_lock_keys)
    monkeypatch.setattr(writer, "_connect", recorded_writer_connect)

    up_run = _begin_helper(writer, SourceKind.TRANSACTION)
    up_envelope = envelope_for_document(
        SourceKind.TRANSACTION,
        {
            **base, "_id": "mongo-txn-upsert", "transactionId": "gateway-txn-1",
            "createdAt": f"2026-07-{upsert_day:02d}T00:00:00Z",
            "updatedAt": f"2026-07-{upsert_day:02d}T00:00:00Z",
        },
        run_id=up_run,
        observed_at=OBSERVED_AT,
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        deletion = executor.submit(deleter.delete_record, delete_event)
        assert delete_held_mid_lock.wait(5), "deleter never acquired initial scope lock"

        upsert = executor.submit(
            writer.apply_batch,
            SourceKind.TRANSACTION,
            [up_envelope],
            partition_key="2026-07-23",
        )
        try:
            assert upsert_connected.wait(5), "upsert never opened connection"
            observed = None
            deadline = time.monotonic() + 5
            with live_store.connect() as observer:
                observer.autocommit = True
                while time.monotonic() < deadline:
                    if upsert.done():
                        observed = "upsert_finished_early"
                        break
                    waiting = observer.execute(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                        (upsert_pid[-1],),
                    ).fetchone()
                    if waiting and waiting[0] == "Lock":
                        observed = "upsert_waiting_on_database_lock"
                        break
                    time.sleep(0.02)
            assert observed == "upsert_waiting_on_database_lock", (
                f"upsert was not serialized against deleter holding scope lock: {observed}"
            )
        finally:
            release_deleter.set()

        del_res = deletion.result(timeout=10)
        up_res = upsert.result(timeout=10)

    assert del_res.outcome is DeleteOutcome.APPLIED
    if survives:
        assert len(up_res.valid_snapshot_checksums) == 1
        with live_store.connect() as conn:
            assert conn.execute(
                "SELECT 1 FROM core.transactions WHERE transaction_id = %s",
                (canonical_target,),
            ).fetchone() is not None
    else:
        assert len(up_res.valid_snapshot_checksums) == 0
        assert up_res.quarantine_reason_counts.get(QuarantineReason.SOURCE_DELETED.value, 0) == 1
        with live_store.connect() as conn:
            assert conn.execute(
                "SELECT 1 FROM core.transactions WHERE transaction_id = %s",
                (canonical_target,),
            ).fetchone() is None


@pytest.mark.requires_live_env
def test_undeclared_tenant_delete_and_upsert_lock_hierarchy(live_store: Any) -> None:
    """Delete with undeclared tenant infers candidate and acquires locks without deadlock."""
    tenant, _ = _seed_two_tenants(live_store)
    writer = live_store.store
    deleter = live_store.build()

    place = store_id_for_place("place-del-inferred")
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) VALUES (%s, %s, %s, %s)",
            (place, tenant, brand_id_for_merchant("merchant-a"), "place-del-inferred"),
        )
        conn.execute("""
            ALTER TABLE core.transactions
                ADD COLUMN IF NOT EXISTS source_transaction_id TEXT,
                ADD COLUMN IF NOT EXISTS member_id UUID,
                ADD COLUMN IF NOT EXISTS event_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS observation_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS payment_time TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS gross_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS discount_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS net_amount NUMERIC,
                ADD COLUMN IF NOT EXISTS currency TEXT,
                ADD COLUMN IF NOT EXISTS payment_method TEXT,
                ADD COLUMN IF NOT EXISTS transaction_status TEXT,
                ADD COLUMN IF NOT EXISTS refund_of_transaction_id UUID,
                ADD COLUMN IF NOT EXISTS price_schedule_id UUID,
                ADD COLUMN IF NOT EXISTS promotion_id UUID,
                ADD COLUMN IF NOT EXISTS source_system TEXT,
                ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ
        """)

    base = {
        "orderId": "shared-order-inferred", "merchant": "merchant-a", "place": "place-del-inferred",
        "amount": 100, "amountPaid": 100, "currency": "TWD",
        "payGateway": "card", "status": "succeeded",
    }
    _, envelope, landed = _land(
        writer,
        SourceKind.TRANSACTION,
        {
            **base, "_id": "mongo-txn-inferred", "transactionId": "gateway-txn-inferred",
            "createdAt": "2026-07-20T00:00:00Z", "updatedAt": "2026-07-20T00:00:00Z",
        },
    )
    assert landed.valid_loaded == 1
    canonical_target = transaction_id_for_source("shared-order-inferred")

    moment = datetime(2026, 7, 22, tzinfo=UTC)
    del_run = _begin_helper(deleter, SourceKind.TRANSACTION)
    delete_event = DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, envelope.source_id, tenant_id=None),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="d" * 64,
        run_id=del_run,
    )

    del_res = deleter.delete_record(delete_event)
    assert del_res.outcome is DeleteOutcome.APPLIED
    assert del_res.tenant_id == tenant

    # Stale upsert at day 21 must be quarantined
    _, _, up_res = _land(
        writer,
        SourceKind.TRANSACTION,
        {
            **base, "_id": "mongo-txn-inferred-stale", "transactionId": "gateway-txn-inferred",
            "createdAt": "2026-07-21T00:00:00Z", "updatedAt": "2026-07-21T00:00:00Z",
        },
    )
    assert up_res.valid_loaded == 0
    assert up_res.quarantine_reason_counts.get(QuarantineReason.SOURCE_DELETED.value, 0) == 1

    # Newer upsert at day 23 must succeed
    _, _, up_res_newer = _land(
        writer,
        SourceKind.TRANSACTION,
        {
            **base, "_id": "mongo-txn-inferred-newer", "transactionId": "gateway-txn-inferred",
            "createdAt": "2026-07-23T00:00:00Z", "updatedAt": "2026-07-23T00:00:00Z",
        },
    )
    assert up_res_newer.valid_loaded == 1
    with live_store.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM core.transactions WHERE transaction_id = %s",
            (canonical_target,),
        ).fetchone() is not None


@pytest.mark.requires_live_env
@pytest.mark.parametrize("dependency", ["refund", "machine_cycle"])
def test_delete_handles_existing_canonical_transaction_fk(live_store, dependency) -> None:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    place = store_id_for_place("place-a")
    with live_store.connect() as conn:
        conn.execute(
            "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) VALUES (%s, %s, %s, %s)",
            (place, tenant, brand_id_for_merchant("merchant-a"), "place-a"),
        )
    _, envelope, projected = _land(
        store,
        SourceKind.TRANSACTION,
        {
            "_id": "mongo-transaction-row",
            "transactionId": "gateway-transaction-1",
            "orderId": "shared-order-1",
            "merchant": "merchant-a",
            "place": "place-a",
            "amount": 100,
            "currency": "TWD",
            "amountPaid": 100,
            "payGateway": "card",
            "status": "succeeded",
            "createdAt": "2026-07-21T00:00:00Z",
            "updatedAt": "2026-07-21T00:00:00Z",
        },
    )
    assert projected.valid_loaded == 1, projected.quarantine_reason_counts
    target = transaction_id_for_source("shared-order-1")
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    with live_store.connect() as conn:
        if dependency == "refund":
            conn.execute(
                "INSERT INTO core.transactions (transaction_id, store_id, refund_of_transaction_id) VALUES (%s, %s, %s)",
                (uuid.uuid4(), place, target),
            )
        else:
            machine = uuid.uuid4()
            conn.execute(
                "INSERT INTO core.machines (machine_id, store_id) VALUES (%s, %s)",
                (machine, place),
            )
            conn.execute(
                "INSERT INTO core.machine_cycles (cycle_id, store_id, machine_id, transaction_id, cycle_start_time, cycle_end_time) VALUES (%s, %s, %s, %s, %s, %s)",
                (uuid.uuid4(), place, machine, target, moment, moment),
            )
    event = DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, envelope.source_id, tenant),
        source_version=version_from_timestamp(moment),
        purged_at=moment,
        source_snapshot_id=str(uuid.uuid4()),
        tombstone_hash="d" * 64,
        run_id=_begin_helper(store, SourceKind.TRANSACTION),
    )
    result = store.delete_record(event)
    assert not result.rejected
    assert result.retained_targets == ("core.transactions",)
    tombstone = live_store.build().get_tombstone(
        tenant, SourceKind.TRANSACTION, envelope.source_id
    )
    assert tombstone is not None
    assert tombstone.retained_targets == ("core.transactions",)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("dependency", ["refund", "machine_cycle"])
@pytest.mark.parametrize("version_delta", [0, 1])
def test_retained_transaction_replay_survives_restart_and_dependency_release(
    live_store, dependency, version_delta
) -> None:
    test_delete_handles_existing_canonical_transaction_fk(live_store, dependency)
    tenant = tenant_id_for_merchant("merchant-a")
    source_id = "gateway-transaction-1"
    target = transaction_id_for_source("shared-order-1")
    store = live_store.build()
    recorded = store.get_tombstone(tenant, SourceKind.TRANSACTION, source_id)
    assert recorded is not None
    event = DeleteEvent(
        scope=DeleteScope(SourceKind.TRANSACTION, source_id, tenant),
        source_version=recorded.source_version,
        purged_at=recorded.purged_at,
        source_snapshot_id=recorded.source_snapshot_id,
        tombstone_hash=recorded.tombstone_hash,
        run_id=recorded.run_id,
    )
    replay = store.delete_record(event)
    assert replay.outcome is DeleteOutcome.REPLAYED
    assert replay.retained_targets == ("core.transactions",)
    restarted = live_store.build()
    readback = restarted.get_tombstone(tenant, SourceKind.TRANSACTION, source_id)
    assert readback is not None
    assert readback.retained_targets == replay.retained_targets
    with live_store.connect() as conn:
        assert conn.execute(
            "SELECT canonical_id FROM data_plane.canonical_lineage "
            "WHERE tenant_id = %s AND source_kind = %s AND source_id = %s "
            "AND canonical_table = 'core.transactions'",
            (tenant, SourceKind.TRANSACTION.value, source_id),
        ).fetchall() == [(target,)]
        if dependency == "refund":
            conn.execute(
                "DELETE FROM core.transactions WHERE refund_of_transaction_id = %s",
                (target,),
            )
        else:
            conn.execute("DELETE FROM core.machine_cycles WHERE transaction_id = %s", (target,))
    released_event = replace(event, source_version=event.source_version + version_delta)
    deleted = restarted.delete_record(released_event)
    assert deleted.outcome is (DeleteOutcome.REPLAYED if version_delta == 0 else DeleteOutcome.APPLIED)
    assert deleted.retained_targets == ()
    with live_store.connect() as conn:
        assert conn.execute(
            "SELECT 1 FROM core.transactions WHERE transaction_id = %s", (target,)
        ).fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM data_plane.canonical_lineage "
            "WHERE tenant_id = %s AND source_kind = %s AND source_id = %s",
            (tenant, SourceKind.TRANSACTION.value, source_id),
        ).fetchone() is None
    final_store = live_store.build()
    final = final_store.get_tombstone(tenant, SourceKind.TRANSACTION, source_id)
    assert final is not None and final.retained_targets == ()
    again = final_store.delete_record(released_event)
    assert again.outcome is DeleteOutcome.REPLAYED
    assert again.purged_row_count == deleted.purged_row_count


@pytest.mark.requires_live_env
def test_tombstone_only_does_not_fail_later_empty_run(live_store) -> None:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    event = _event_for(tenant, "campaign-a", moment, _begin_helper(store))
    recorded = store.tombstone_record(event)
    assert recorded.purged_row_count == 0
    assert recorded.retained_targets == ("data_plane.domain_inputs",)
    assert _domain_input_rows(live_store.connect, "campaign-a") == [(tenant, "campaign-a")]
    run_id = _begin_helper(store)
    empty = aggregate_checksum([])
    result = store.reconcile(run_id, SourceKind.CAMPAIGN, 0, empty, empty)
    store.complete_run(
        run_id,
        final_cursor=None,
        processed_count=0,
        reconciliation=result,
        partition_complete=True,
        finished_at=moment,
    )
    with live_store.connect() as conn:
        status = conn.execute(
            "SELECT status FROM data_plane.ingestion_runs WHERE run_id = %s", (run_id,)
        ).fetchone()
    assert result.reconciled, (
        f"Intentional TOMBSTONE_PURGE retention blocks unrelated empty run: "
        f"drift={result.sink_delete_drift}, status={status}"
    )
    assert status == ("SUCCEEDED",)


@pytest.mark.requires_live_env
def test_tombstone_to_sink_delete_readback_has_no_removed_retained_target(live_store) -> None:
    tenant, _ = _seed_two_tenants(live_store)
    store = live_store.store
    moment = datetime(2026, 7, 22, tzinfo=UTC)
    event = _event_for(tenant, "campaign-a", moment, _begin_helper(store))
    first = store.tombstone_record(event)
    assert first.retained_targets == ("data_plane.domain_inputs",)
    deleted = store.delete_record(event)
    assert _domain_input_rows(live_store.connect, "campaign-a") == []
    assert deleted.purged_row_count == 1
    readback = live_store.build().get_tombstone(tenant, SourceKind.CAMPAIGN, "campaign-a")
    assert readback is not None
    assert deleted.retained_targets == () and readback.retained_targets == (), (
        f"Deleted all targets but durable audit still says retained: "
        f"result={deleted.as_dict()}, readback={readback}"
    )
