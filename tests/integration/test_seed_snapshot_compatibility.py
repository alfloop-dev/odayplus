"""Offline compatibility regression tests for seed snapshot expansion, daily updates, and DEV candidate readback.

Compared baselines (inspected read-only without mutating parent task or workflows):
- ``origin/dev`` (includes PRs #1900, #1901, #1916, #1920)
- ``#1899`` candidate head ``6d0e0d9f1`` (``fix/seed-dev-stage2-snapshot-readback-261211``)
- ``origin/seed-dev-data-backfill`` at ``fc2cd0048`` (daily orders tick and ``72b9fbceb`` ``--no-resume`` dimensions)

Scope boundary:
- Proves offline, zero-external-service compatibility across ``origin/dev`` product APIs.
- Real model training, MLflow registration, and human promotion approvals remain on
  parent task ``ODP-PRODUCTION-MODEL-REGISTRY-001``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from mlflow.tracking import MlflowClient

from apps.api.oday_api.main import create_app
from apps.data_platform import source as data_platform_source
from apps.data_platform.config import DataPlaneConfig
from apps.data_platform.contracts import (
    BackfillWindow,
    ProjectionBatchResult,
    ReconciliationResult,
    SourceEnvelope,
    SourceKind,
)
from apps.data_platform.dlt_runtime import RawLoadResult
from apps.data_platform.identifiers import (
    brand_id_for_merchant,
    store_id_for_place,
    tenant_id_for_merchant,
)
from apps.data_platform.mapping import (
    MerchantIdentity,
    SourceContractError,
    StoreIdentity,
    project_place,
    project_transaction,
)
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.source import SNAPSHOT_SOURCE_KINDS, MongoSource
from apps.data_platform.store_opening import (
    STORE_OPENING_RUN_NAMESPACE,
    StoreOpeningBackfillEngine,
    TenantIsolationError,
    UnauthoritativeStoreOpeningError,
)
from models.shared_ml.registry import ModelStage
from modules.external_data.connectors.store_opening import StoreOpeningAuthorityConnector
from modules.heatzone.domain import scoring as heatzone_scoring
from modules.learninghub import (
    InMemoryLearningHubRepository,
    LearningHubService,
    MlflowRegistryAdapter,
)
from modules.learninghub.domain.dataset_snapshot import DatasetSnapshotError
from modules.learninghub.infrastructure.mlflow_adapter import (
    LearningHubRuntimeConfigurationError,
)
from product_ops.data_platform.backfill import BACKFILL_RECEIPT_PREFIX
from product_ops.data_platform.backfill import main as backfill_main
from product_ops.modeling.release import MODEL_SPECS
from shared.auth import Role
from shared.infrastructure.persistence import (
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from tests.data.test_pit_snapshot import geographic_row  # noqa: F401
from tests.integration._authz import auth_headers
from tests.integration._learninghub_fixtures import model_version

MERCHANT_SITESCORE = "ODP-DEMO-SITESCORE-001"
SIMULATED_SOURCE_ID = "store_opening_authority"
SIMULATED_OPENING_PROVENANCE_NOTE = (
    "SIMULATED per owner decision 2026-12-01: opening date modelled by the synthetic "
    "generator for this demo store; not a real registry or merchant record."
)


# ---------------------------------------------------------------------------
# 1. Store opening: legacy v1 settle -> content-addressed snapshot expansion
# ---------------------------------------------------------------------------


@pytest.fixture
def opening_sqlite_conn():
    """In-memory SQLite schema matching current StoreOpeningBackfillEngine tables."""
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE stores (
            store_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            source_store_id TEXT,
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


_READBACK_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py"
)


@lru_cache(maxsize=1)
def _load_readback_module():
    spec = importlib.util.spec_from_file_location(
        "odp_simulated_history_readback_compat", _READBACK_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _content_addressed_snapshot_id(
    merchant: str, records: Sequence[dict[str, str]]
) -> uuid.UUID:
    """Delegate to shared content-addressed opening snapshot derivation."""
    return _load_readback_module().content_addressed_opening_snapshot_id(merchant, records)


def _opening_record(
    *,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
    opened_on: str,
    snapshot_id: uuid.UUID | None = None,
    source_id: str = SIMULATED_SOURCE_ID,
    authority_type: str = "SIMULATED_ASSUMPTION",
    provenance_note: str = SIMULATED_OPENING_PROVENANCE_NOTE,
) -> dict[str, str]:
    record: dict[str, str] = {
        "source_id": source_id,
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": opened_on,
        "authority_type": authority_type,
        "provenance_note": provenance_note,
    }
    if snapshot_id is not None:
        record["snapshot_id"] = str(snapshot_id)
    return record


def test_simulated_authority_source_allowlist_and_inference_guard() -> None:
    connector = StoreOpeningAuthorityConnector()
    snapshot_id = uuid.uuid4()
    tenant_id = tenant_id_for_merchant(MERCHANT_SITESCORE)
    store_id = store_id_for_place(f"{MERCHANT_SITESCORE}-001")

    accepted = connector.validate_record(
        _opening_record(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            store_id=store_id,
            opened_on="2026-03-10",
        )
    )
    assert accepted.source_id == SIMULATED_SOURCE_ID
    assert accepted.authority_type == "SIMULATED_ASSUMPTION"
    assert accepted.opened_on == date(2026, 3, 10)
    assert accepted.created_at_ignored is True

    for bad_source in ("simulated_dev_seed", "seed-dev-data"):
        with pytest.raises(UnauthoritativeStoreOpeningError, match="Unapproved source identity"):
            connector.validate_record(
                _opening_record(
                    snapshot_id=snapshot_id,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    opened_on="2026-03-10",
                    source_id=bad_source,
                )
            )

    inferred_record = {
        **_opening_record(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            store_id=store_id,
            opened_on="2026-03-10",
        ),
        "inferred_from_created_at": True,
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="never be inferred"):
        connector.validate_record(inferred_record)

    timestamp_copy = {
        **_opening_record(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            store_id=store_id,
            opened_on="2026-03-10T00:00:00Z",
        ),
        "created_at": "2026-03-10T00:00:00Z",
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="matches raw created_at"):
        connector.validate_record(timestamp_copy)


def test_legacy_v1_settle_then_content_addressed_expansion_preserves_prior_snapshot(
    opening_sqlite_conn: sqlite3.Connection,
) -> None:
    tenant_id = tenant_id_for_merchant(MERCHANT_SITESCORE)
    store_ids = [store_id_for_place(f"{MERCHANT_SITESCORE}-00{i}") for i in (1, 2, 3)]
    dates = ("2026-03-10", "2026-04-01", "2026-07-15")
    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, store_name, opened_on) VALUES (?, ?, ?, NULL)",
        [(str(sid), str(tenant_id), f"Store {i}") for i, sid in enumerate(store_ids, start=1)],
    )
    opening_sqlite_conn.commit()

    connector = StoreOpeningAuthorityConnector(db_conn=opening_sqlite_conn)
    snapshot_v1 = uuid.uuid5(
        uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{MERCHANT_SITESCORE}/v1"
    )
    run_v1 = uuid.uuid5(STORE_OPENING_RUN_NAMESPACE, f"{tenant_id}:{snapshot_v1}")
    v1_records = [
        _opening_record(
            snapshot_id=snapshot_v1,
            tenant_id=tenant_id,
            store_id=sid,
            opened_on=opened,
        )
        for sid, opened in zip(store_ids[:2], dates[:2], strict=True)
    ]

    connector.backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids[:2],
    )
    # Simulate a pre-#1900 legacy run with NULL finished_at.
    opening_sqlite_conn.execute(
        "UPDATE ingestion_runs SET finished_at = NULL WHERE run_id = ?",
        (str(run_v1),),
    )
    opening_sqlite_conn.commit()

    expanded_v1_attempt = [
        _opening_record(
            snapshot_id=snapshot_v1,
            tenant_id=tenant_id,
            store_id=sid,
            opened_on=opened,
        )
        for sid, opened in zip(store_ids, dates, strict=True)
    ]
    for dry_run in (True, False):
        with pytest.raises(UnauthoritativeStoreOpeningError, match="membership"):
            connector.backfill(
                snapshot_id=snapshot_v1,
                tenant_id=tenant_id,
                records=expanded_v1_attempt,
                eligible_store_ids=store_ids,
                dry_run=dry_run,
            )
    assert opening_sqlite_conn.execute(
        "SELECT finished_at FROM ingestion_runs WHERE run_id = ?", (str(run_v1),)
    ).fetchone() == (None,)
    assert opening_sqlite_conn.execute(
        "SELECT opened_on FROM stores WHERE store_id = ?", (str(store_ids[2]),)
    ).fetchone() == (None,)

    base_expanded = [
        _opening_record(tenant_id=tenant_id, store_id=sid, opened_on=opened)
        for sid, opened in zip(store_ids, dates, strict=True)
    ]
    snapshot_v2 = _content_addressed_snapshot_id(MERCHANT_SITESCORE, base_expanded)
    assert snapshot_v2 != snapshot_v1
    assert snapshot_v2 == _content_addressed_snapshot_id(
        MERCHANT_SITESCORE, list(reversed(base_expanded))
    )
    v2_records = [dict(row, snapshot_id=str(snapshot_v2)) for row in base_expanded]

    # Dry-run of expanded snapshot succeeds without mutating stores or lineage.
    preview = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids,
        dry_run=True,
    )
    assert preview.processed_count == 3
    assert preview.updated_count == 3
    assert opening_sqlite_conn.execute(
        "SELECT opened_on FROM stores WHERE store_id = ?", (str(store_ids[2]),)
    ).fetchone() == (None,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (1,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage"
    ).fetchone() == (2,)

    # Settle legacy v1 run via exact replay of original 2 records.
    connector.backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids[:2],
        dry_run=False,
    )
    v1_started, v1_finished = opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?", (str(run_v1),)
    ).fetchone()
    assert v1_finished is not None and v1_finished >= v1_started

    # Capture BOTH v1 lineage tables before v2 can rewrite any prior evidence.
    v1_canonical = opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage WHERE source_snapshot_id = ? ORDER BY canonical_id",
        (str(snapshot_v1),),
    ).fetchall()
    v1_authority = opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage "
        "WHERE source_snapshot_id = ? ORDER BY store_id",
        (str(snapshot_v1),),
    ).fetchall()
    assert len(v1_canonical) == len(v1_authority) == 2

    # Missing coverage from the preserved supervisor-workspace regression:
    # reject a bad daily batch AFTER scoped legacy settlement, without losing
    # its completion clock, even when the new store is processed first.
    settled_runs = opening_sqlite_conn.execute("SELECT * FROM ingestion_runs").fetchall()
    existing = v2_records[0]
    added = v2_records[-1]
    for invalid, message in (
        (dict(existing, source_id="UNKNOWN"), "Unapproved source identity"),
        (v1_records[0], "does not match target snapshot"),
        (dict(existing, opened_on="2026-09-09"), "Conflicting authoritative opened_on"),
    ):
        with pytest.raises(UnauthoritativeStoreOpeningError, match=message):
            connector.backfill(
                snapshot_id=snapshot_v2,
                tenant_id=tenant_id,
                records=[added, v2_records[1], invalid],
                eligible_store_ids=store_ids,
            )
        assert opening_sqlite_conn.execute(
            "SELECT opened_on FROM stores WHERE store_id = ?", (str(store_ids[2]),)
        ).fetchone() == (None,)
        assert opening_sqlite_conn.execute("SELECT * FROM ingestion_runs").fetchall() == settled_runs
        assert opening_sqlite_conn.execute(
            "SELECT * FROM canonical_lineage ORDER BY canonical_id"
        ).fetchall() == v1_canonical
        assert opening_sqlite_conn.execute(
            "SELECT * FROM store_opening_authority_lineage ORDER BY store_id"
        ).fetchall() == v1_authority

    # Apply expanded content-addressed snapshot.
    applied = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids,
        dry_run=False,
    )
    assert applied.updated_count == 3
    assert opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage WHERE source_snapshot_id = ? ORDER BY canonical_id",
        (str(snapshot_v1),),
    ).fetchall() == v1_canonical
    assert opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage "
        "WHERE source_snapshot_id = ? ORDER BY store_id",
        (str(snapshot_v1),),
    ).fetchall() == v1_authority
    run_v2 = uuid.uuid5(STORE_OPENING_RUN_NAMESPACE, f"{tenant_id}:{snapshot_v2}")
    v2_started, v2_finished = opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?", (str(run_v2),)
    ).fetchone()
    assert v2_finished is not None and v2_finished >= v2_started

    assert opening_sqlite_conn.execute(
        "SELECT opened_on FROM stores ORDER BY opened_on"
    ).fetchall() == [(d,) for d in dates]
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage WHERE source_snapshot_id = ?",
        (str(snapshot_v1),),
    ).fetchone() == (2,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage WHERE source_snapshot_id = ?",
        (str(snapshot_v2),),
    ).fetchone() == (3,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM canonical_lineage").fetchone() == (5,)
    assert opening_sqlite_conn.execute(
        "SELECT DISTINCT source_id, authority_type FROM store_opening_authority_lineage"
    ).fetchall() == [(SIMULATED_SOURCE_ID, "SIMULATED_ASSUMPTION")]
    lineage_before_replay = opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage ORDER BY source_snapshot_id, canonical_id"
    ).fetchall()
    authority_before_replay = opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage ORDER BY source_snapshot_id, store_id"
    ).fetchall()

    # Replay expanded batch in reversed order: deterministic snapshot ID & idempotent.
    reordered = [dict(row, snapshot_id=str(snapshot_v2)) for row in reversed(base_expanded)]
    replay = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=reordered,
        eligible_store_ids=store_ids,
        dry_run=False,
    )
    assert replay.updated_count == 3
    assert opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage WHERE source_snapshot_id = ? ORDER BY canonical_id",
        (str(snapshot_v1),),
    ).fetchall() == v1_canonical
    assert opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage "
        "WHERE source_snapshot_id = ? ORDER BY store_id",
        (str(snapshot_v1),),
    ).fetchall() == v1_authority
    assert opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?", (str(run_v1),)
    ).fetchone() == (v1_started, v1_finished)
    assert opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?", (str(run_v2),)
    ).fetchone() == (v2_started, v2_finished)
    assert opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage ORDER BY source_snapshot_id, canonical_id"
    ).fetchall() == lineage_before_replay
    assert opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage ORDER BY source_snapshot_id, store_id"
    ).fetchall() == authority_before_replay


@pytest.mark.parametrize("dry_run", [True, False])
def test_opening_record_snapshot_mismatch_leaves_no_projection(
    opening_sqlite_conn: sqlite3.Connection,
    dry_run: bool,
) -> None:
    tenant_id = tenant_id_for_merchant(MERCHANT_SITESCORE)
    store_ids = [store_id_for_place(f"{MERCHANT_SITESCORE}-00{i}") for i in (1, 2)]
    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, store_name) VALUES (?, ?, ?)",
        [(str(sid), str(tenant_id), f"Store {i}") for i, sid in enumerate(store_ids)],
    )
    opening_sqlite_conn.commit()
    base = [
        _opening_record(tenant_id=tenant_id, store_id=sid, opened_on="2026-03-10")
        for sid in store_ids
    ]
    target = _content_addressed_snapshot_id(MERCHANT_SITESCORE, base)
    foreign = uuid.uuid5(uuid.NAMESPACE_URL, "odayplus/offline/foreign-opening-snapshot")
    records = [dict(row, snapshot_id=str(target)) for row in base]
    records[1]["snapshot_id"] = str(foreign)
    stores_before = opening_sqlite_conn.execute("SELECT * FROM stores ORDER BY store_id").fetchall()

    with pytest.raises(UnauthoritativeStoreOpeningError, match="does not match target snapshot"):
        StoreOpeningAuthorityConnector(db_conn=opening_sqlite_conn).backfill(
            snapshot_id=target,
            tenant_id=tenant_id,
            records=records,
            eligible_store_ids=store_ids,
            dry_run=dry_run,
        )

    assert opening_sqlite_conn.execute(
        "SELECT * FROM stores ORDER BY store_id"
    ).fetchall() == stores_before
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (0,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM canonical_lineage").fetchone() == (0,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage"
    ).fetchone() == (0,)


def test_expanded_snapshot_conflict_rolls_back_without_mutating_new_or_existing_stores(
    opening_sqlite_conn: sqlite3.Connection,
) -> None:
    tenant_id = tenant_id_for_merchant(MERCHANT_SITESCORE)
    store_ids = [store_id_for_place(f"{MERCHANT_SITESCORE}-00{i}") for i in (1, 2, 3)]
    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, store_name, opened_on) VALUES (?, ?, ?, NULL)",
        [(str(sid), str(tenant_id), f"Store {i}") for i, sid in enumerate(store_ids, start=1)],
    )
    opening_sqlite_conn.commit()

    engine = StoreOpeningBackfillEngine(db_conn=opening_sqlite_conn)
    snapshot_v1 = uuid.uuid5(
        uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{MERCHANT_SITESCORE}/v1"
    )
    v1_records = [
        _opening_record(
            snapshot_id=snapshot_v1,
            tenant_id=tenant_id,
            store_id=sid,
            opened_on=opened,
        )
        for sid, opened in zip(store_ids[:2], ("2026-03-10", "2026-04-01"), strict=True)
    ]
    engine.run_backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids[:2],
    )

    prior_runs = opening_sqlite_conn.execute("SELECT * FROM ingestion_runs").fetchall()
    prior_canonical = opening_sqlite_conn.execute("SELECT * FROM canonical_lineage").fetchall()
    prior_authority = opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage"
    ).fetchall()
    # Process the new store first so the later conflict must roll back a real
    # store update and authority-lineage insert, not just reject before writes.
    conflicting_base = [
        _opening_record(tenant_id=tenant_id, store_id=store_ids[2], opened_on="2026-07-15"),
        _opening_record(tenant_id=tenant_id, store_id=store_ids[1], opened_on="2026-04-01"),
        _opening_record(tenant_id=tenant_id, store_id=store_ids[0], opened_on="2026-09-09"),
    ]
    snapshot_v2 = _content_addressed_snapshot_id(MERCHANT_SITESCORE, conflicting_base)
    v2_records = [dict(row, snapshot_id=str(snapshot_v2)) for row in conflicting_base]

    with pytest.raises(UnauthoritativeStoreOpeningError, match="Conflicting authoritative opened_on"):
        engine.run_backfill(
            snapshot_id=snapshot_v2,
            tenant_id=tenant_id,
            records=v2_records,
            eligible_store_ids=store_ids,
        )

    assert opening_sqlite_conn.execute(
        "SELECT store_id, opened_on FROM stores ORDER BY store_name"
    ).fetchall() == [
        (str(store_ids[0]), "2026-03-10"),
        (str(store_ids[1]), "2026-04-01"),
        (str(store_ids[2]), None),
    ]
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (1,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage WHERE source_snapshot_id = ?",
        (str(snapshot_v2),),
    ).fetchone() == (0,)
    assert opening_sqlite_conn.execute("SELECT * FROM ingestion_runs").fetchall() == prior_runs
    assert opening_sqlite_conn.execute("SELECT * FROM canonical_lineage").fetchall() == prior_canonical
    assert opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage"
    ).fetchall() == prior_authority


# ---------------------------------------------------------------------------
# 2. Daily incremental UTC orders & --no-resume dimension backfill
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self._documents = documents

    def sort(self, *_: object) -> _FakeCursor:
        return self

    def limit(self, count: int) -> _FakeCursor:
        self._documents = self._documents[:count]
        return self

    def batch_size(self, _: int) -> _FakeCursor:
        return self

    def __iter__(self) -> Iterator[dict[str, object]]:
        return iter(dict(doc) for doc in self._documents)

    def close(self) -> None:
        return None


class _FakeMongoCollection:
    def __init__(self, documents: Sequence[dict[str, object]]) -> None:
        self.documents = list(documents)
        self.queries: list[dict[str, object]] = []
        self.used_sessions: list[object] = []

    @classmethod
    def _matches(cls, document: dict[str, object], query: dict[str, object]) -> bool:
        for key, condition in query.items():
            if key == "$and":
                if not all(cls._matches(document, part) for part in condition):
                    return False
            elif key == "$or":
                if not any(cls._matches(document, part) for part in condition):
                    return False
            else:
                value = document.get(key)
                if value is None:
                    return False
                assert isinstance(condition, dict)
                for operator, bound in condition.items():
                    bound_cmp = str(bound) if key == "_id" else bound
                    if operator == "$gte" and not (value >= bound_cmp):
                        return False
                    if operator == "$lt" and not (value < bound_cmp):
                        return False
                    if operator == "$gt" and not (value > bound_cmp):
                        return False
        return True

    def find(
        self, query: dict[str, object], projection: object = None, **kwargs: object
    ) -> _FakeCursor:
        del projection
        self.queries.append(query)
        self.used_sessions.append(kwargs.get("session"))
        matched = sorted(
            (doc for doc in self.documents if self._matches(doc, query)),
            key=lambda doc: str(doc["_id"]),
        )
        return _FakeCursor(matched)


class _FakeMongoDatabase:
    def __init__(self, collections: dict[str, _FakeMongoCollection]) -> None:
        self._collections = collections
        self.snapshot_requests: list[bool] = []
        self.snapshot_session = object()
        self.client = self

    def start_session(self, *, snapshot: bool = False):
        self.snapshot_requests.append(snapshot)
        return nullcontext(self.snapshot_session)

    def __getitem__(self, name: str) -> _FakeMongoCollection:
        return self._collections[name]


class _MemoryRawLoader:
    def __init__(self) -> None:
        self.loaded_by_kind: dict[SourceKind, set[str]] = {}

    def load(
        self, source_kind: SourceKind, envelopes: Sequence[SourceEnvelope]
    ) -> RawLoadResult:
        bucket = self.loaded_by_kind.setdefault(source_kind, set())
        bucket.update(env.source_snapshot_id for env in envelopes)
        return RawLoadResult(source_kind, len(envelopes), ("memory-raw",))


class _MemoryLookup:
    def __init__(self, merchant_id: str, place_ids: Sequence[str]) -> None:
        self._merchant = MerchantIdentity(
            source_merchant_id=merchant_id,
            tenant_id=tenant_id_for_merchant(merchant_id),
            brand_id=brand_id_for_merchant(merchant_id),
        )
        self._places = {
            pid: StoreIdentity(
                source_place_id=pid,
                source_merchant_id=merchant_id,
                tenant_id=self._merchant.tenant_id,
                brand_id=self._merchant.brand_id,
                store_id=store_id_for_place(pid),
            )
            for pid in place_ids
        }

    def require_merchant(self, source_merchant_id: str) -> MerchantIdentity:
        assert source_merchant_id == self._merchant.source_merchant_id
        return self._merchant

    def require_place(self, source_place_id: str) -> StoreIdentity:
        return self._places[source_place_id]

    def require_device(self, source_device_id: str) -> object:
        raise KeyError(source_device_id)


class _MemoryCanonicalStore:
    def __init__(self, lookup: _MemoryLookup) -> None:
        self._lookup = lookup
        self.checkpoints: dict[tuple[SourceKind, str], str] = {}
        self.run_windows: list[tuple[SourceKind, str, BackfillWindow | None]] = []
        self.run_valid: dict[str, list[str]] = {}
        self.run_quarantine: dict[str, dict[str, str]] = {}
        self.canonical_snapshots: set[str] = set()
        self.place_store_ids: set[uuid.UUID] = set()
        self.completed: list[tuple[str, dict[str, object]]] = []

    def install(self) -> None:
        return None

    def begin_run(
        self,
        run_id: str,
        source_kind: SourceKind,
        partition_key: str,
        resumed_from: str | None,
        started_at: datetime,
        *,
        window: BackfillWindow | None = None,
    ) -> None:
        del resumed_from, started_at
        self.run_windows.append((source_kind, partition_key, window))
        self.run_valid[run_id] = []
        self.run_quarantine[run_id] = {}

    def apply_batch(
        self,
        source_kind: SourceKind,
        envelopes: Sequence[SourceEnvelope],
        *,
        partition_key: str,
    ) -> ProjectionBatchResult:
        del partition_key
        valid: list[str] = []
        reasons: dict[str, int] = {}
        for envelope in envelopes:
            try:
                if source_kind is SourceKind.ORDERS:
                    project_transaction(envelope, self._lookup)
                elif source_kind is SourceKind.PLACE:
                    place = project_place(envelope, self._lookup)
                    self.place_store_ids.add(place.store_id)
                else:
                    raise AssertionError(f"Unsupported test source kind: {source_kind}")
            except SourceContractError as exc:
                reason = exc.reason_code.value
                reasons[reason] = reasons.get(reason, 0) + 1
                self.run_quarantine[envelope.run_id][envelope.source_snapshot_id] = reason
                continue
            checksum = f"{envelope.source_snapshot_id}:{envelope.content_sha256}"
            valid.append(checksum)
            self.run_valid[envelope.run_id].append(checksum)
            self.canonical_snapshots.add(envelope.source_snapshot_id)
        return ProjectionBatchResult(tuple(valid), reasons)

    def get_checkpoint(
        self,
        source_kind: SourceKind,
        partition_key: str,
        *,
        window: BackfillWindow | None = None,
    ) -> str | None:
        del window
        return self.checkpoints.get((source_kind, partition_key))

    def record_checkpoint(
        self,
        source_kind: SourceKind,
        partition_key: str,
        envelope: SourceEnvelope,
        processed_count: int,
    ) -> None:
        del processed_count
        self.checkpoints[(source_kind, partition_key)] = str(envelope.source_document["_id"])

    def reconcile(
        self,
        run_id: str,
        source_kind: SourceKind,
        source_count: int,
        source_checksum: str,
        valid_checksum: str,
    ) -> ReconciliationResult:
        del source_kind
        valid = self.run_valid[run_id]
        quarantined = self.run_quarantine[run_id]
        reason_counts: dict[str, int] = {}
        for reason in quarantined.values():
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        return ReconciliationResult(
            source_total=source_count,
            valid_loaded=len(valid),
            quarantined_count=len(quarantined),
            raw_count=source_count,
            canonical_count=len(valid),
            source_checksum=source_checksum,
            raw_checksum=source_checksum,
            valid_checksum=valid_checksum,
            canonical_checksum=valid_checksum,
            quarantine_reason_counts=reason_counts,
        )

    def complete_run(self, run_id: str, **kwargs: object) -> None:
        self.completed.append((run_id, dict(kwargs)))

    def fail_run(self, *args: object, **kwargs: object) -> None:
        del args, kwargs


def _offline_data_plane_config() -> DataPlaneConfig:
    return DataPlaneConfig(
        mongo_uri="mongodb+srv://reader:secret@offline.example/fongniao_prod",
        postgres_dsn="postgresql://reader:secret@offline.example/oday",
        batch_size=100,
        max_records_per_run=1_000,
    )


def test_daily_utc_orders_ticks_and_catchup_preserve_distinct_partition_keys_from_taipei_schedule(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Mock(spec=DataPlaneRunner)
    runner.run_partition.side_effect = lambda kind, window, **kwargs: SimpleNamespace(
        as_dict=lambda: {
            "source_kind": kind.value,
            "partition_key": window.partition_key,
            "status": "SUCCEEDED",
        }
    )
    monkeypatch.setattr(DataPlaneRunner, "from_env", lambda: runner)
    monkeypatch.setattr(
        DataPlaneConfig,
        "from_env",
        lambda: SimpleNamespace(max_records_per_run=10_000),
    )

    scenarios = [
        (
            [
                "--kind", "orders",
                "--start", "2026-12-11T00:00:00Z",
                "--end", "2026-12-12T00:00:00Z",
                "--partition-days", "1",
                "--max-partitions", "1",
            ],
            "2026-12-11__2026-12-12",
        ),
        (
            [
                "--kind", "orders",
                "--start", "2026-12-12T00:00:00Z",
                "--end", "2026-12-13T00:00:00Z",
                "--partition-days", "1",
                "--max-partitions", "1",
            ],
            "2026-12-12__2026-12-13",
        ),
        (
            [
                "--kind", "orders",
                "--start", "2026-12-10T00:00:00Z",
                "--end", "2026-12-13T00:00:00Z",
                "--partition-days", "3",
                "--max-partitions", "1",
            ],
            "2026-12-10__2026-12-13",
        ),
        (
            [
                "--kind", "orders",
                "--start", "2026-12-12T00:00:00+08:00",
                "--end", "2026-12-13T00:00:00+08:00",
                "--partition-days", "1",
                "--max-partitions", "1",
            ],
            "2026-12-12@Asia/Taipei",
        ),
    ]

    recorded_keys: list[str] = []
    for argv, expected_key in scenarios:
        runner.reset_mock()
        assert backfill_main(argv) == 0
        kind, window = runner.run_partition.call_args.args
        assert kind is SourceKind.ORDERS
        assert window.partition_key == expected_key
        recorded_keys.append(window.partition_key)

        stdout = capsys.readouterr().out
        receipt_lines = [
            line for line in stdout.splitlines() if line.startswith(BACKFILL_RECEIPT_PREFIX)
        ]
        assert len(receipt_lines) == 1
        receipt = json.loads(receipt_lines[0].removeprefix(BACKFILL_RECEIPT_PREFIX))
        assert receipt["status"] == "SUCCEEDED"
        assert receipt["load_order"] == ["orders"]
        assert receipt["runs"][0]["partition_key"] == expected_key

    assert len(set(recorded_keys)) == 4


def test_daily_incremental_orders_runner_idempotent_replay_and_window_isolation() -> None:
    place_id = f"{MERCHANT_SITESCORE}-001"
    orders_docs = [
        {
            "_id": f"{place_id}-ORD-20261211-01",
            "state": "TRADE_SUCCESS",
            "merchant": MERCHANT_SITESCORE,
            "place": place_id,
            "amount": 120,
            "currency": "TWD",
            "payment": {"payGateway": "card"},
            "createdAt": datetime(2026, 12, 11, 4, 0, tzinfo=UTC),
            "updatedAt": datetime(2026, 12, 11, 4, 0, tzinfo=UTC),
        },
        {
            "_id": f"{place_id}-ORD-20261212-01",
            "state": "TRADE_SUCCESS",
            "merchant": MERCHANT_SITESCORE,
            "place": place_id,
            "amount": 180,
            "currency": "TWD",
            "payment": {"payGateway": "card"},
            "createdAt": datetime(2026, 12, 12, 10, 30, tzinfo=UTC),
            "updatedAt": datetime(2026, 12, 12, 10, 30, tzinfo=UTC),
        },
    ]
    config = _offline_data_plane_config()
    db = _FakeMongoDatabase({"orders": _FakeMongoCollection(orders_docs)})
    raw_loader = _MemoryRawLoader()
    store = _MemoryCanonicalStore(_MemoryLookup(MERCHANT_SITESCORE, [place_id]))
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=db),
        raw_loader=raw_loader,
        canonical_store=store,
    )

    day1 = BackfillWindow(
        datetime(2026, 12, 11, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
        "2026-12-11__2026-12-12",
    )
    day2 = BackfillWindow(
        datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 13, 0, 0, tzinfo=UTC),
        "2026-12-12__2026-12-13",
    )

    summary_1 = runner.run_partition(SourceKind.ORDERS, day1)
    summary_2 = runner.run_partition(SourceKind.ORDERS, day2)
    summary_1_replay = runner.run_partition(SourceKind.ORDERS, day1, resume=False)

    for summary in (summary_1, summary_2, summary_1_replay):
        assert summary.status == "SUCCEEDED"
        assert summary.processed_count == 1
        assert summary.reconciliation.valid_loaded == 1
        assert summary.reconciliation.canonical_count == 1
        assert summary.reconciliation.quarantined_count == 0
        assert summary.reconciliation.reconciled is True

    assert summary_1_replay.reconciliation.source_checksum == summary_1.reconciliation.source_checksum
    assert (
        summary_1_replay.reconciliation.canonical_checksum
        == summary_1.reconciliation.canonical_checksum
    )
    assert len(store.canonical_snapshots) == 2
    assert store.run_windows == [
        (SourceKind.ORDERS, day1.partition_key, day1),
        (SourceKind.ORDERS, day2.partition_key, day2),
        (SourceKind.ORDERS, day1.partition_key, day1),
    ]
    assert db.snapshot_requests == []


def test_dimension_no_resume_backfill_reloads_expanded_places_without_window_bounds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_runner = Mock(spec=DataPlaneRunner)
    cli_runner.run_partition.side_effect = lambda kind, window, **kwargs: SimpleNamespace(
        as_dict=lambda: {"source_kind": kind.value, "status": "SUCCEEDED"}
    )
    monkeypatch.setattr(DataPlaneRunner, "from_env", lambda: cli_runner)
    monkeypatch.setattr(
        DataPlaneConfig,
        "from_env",
        lambda: SimpleNamespace(max_records_per_run=10_000),
    )

    assert (
        backfill_main(
            [
                "--kind", "place",
                "--kind", "merchant",
                "--kind", "device",
                "--start", "2023-11-01T00:00:00Z",
                "--end", "2023-11-02T00:00:00Z",
                "--partition-days", "1",
                "--max-partitions", "2",
                "--no-resume",
            ]
        )
        == 0
    )
    assert [
        (call.args[0], call.kwargs.get("resume"))
        for call in cli_runner.run_partition.call_args_list
    ] == [
        (SourceKind.MERCHANT, False),
        (SourceKind.PLACE, False),
        (SourceKind.DEVICE, False),
    ]
    receipt = json.loads(
        capsys.readouterr().out.strip().removeprefix(BACKFILL_RECEIPT_PREFIX)
    )
    assert receipt["load_order"] == ["merchant", "place", "device"]

    # Real DataPlaneRunner + MongoSource with a prior LIVE-001 checkpoint:
    # --no-resume (resume=False) loads places both before and after the old cursor.
    place_ids = ["A-EXPANDED-001", "LIVE-001", "Z-EXPANDED-002"]
    place_docs = [
        {
            "_id": pid,
            "title": f"Place {pid}",
            "operation": "active",
            "publish": True,
            "type": "laundry",
            "createdAt": "2023-10-01T00:00:00Z",
            "merchant": {"_id": MERCHANT_SITESCORE},
            "geolocation": {"coordinates": [121.5, 25.04]},
        }
        for pid in place_ids
    ]
    config = _offline_data_plane_config()
    place_collection = _FakeMongoCollection(place_docs)
    db = _FakeMongoDatabase({"place": place_collection})
    store = _MemoryCanonicalStore(_MemoryLookup(MERCHANT_SITESCORE, place_ids))
    window = BackfillWindow(
        datetime(2023, 11, 1, 0, 0, tzinfo=UTC),
        datetime(2023, 11, 2, 0, 0, tzinfo=UTC),
        "2023-11-01__2023-11-02",
    )
    store.checkpoints[(SourceKind.PLACE, window.partition_key)] = "LIVE-001"
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=db),
        raw_loader=_MemoryRawLoader(),
        canonical_store=store,
    )

    assert SourceKind.PLACE in SNAPSHOT_SOURCE_KINDS
    summary = runner.run_partition(SourceKind.PLACE, window, resume=False)
    assert summary.status == "SUCCEEDED"
    assert summary.resumed_from is None
    assert summary.processed_count == 3
    assert summary.reconciliation.valid_loaded == 3
    assert summary.reconciliation.canonical_count == 3
    assert summary.reconciliation.quarantined_count == 0
    assert summary.reconciliation.quarantine_reason_counts == {}
    assert summary.reconciliation.reconciled is True
    assert store.place_store_ids == {store_id_for_place(pid) for pid in place_ids}
    assert len(store.canonical_snapshots) == 3
    assert db.snapshot_requests == [True]
    assert place_collection.queries == [{}]
    assert place_collection.used_sessions == [db.snapshot_session]
    assert store.run_windows == [(SourceKind.PLACE, window.partition_key, None)]


# ---------------------------------------------------------------------------
# 3. Existing adapter: four seed model names round-trip as unaliased DEV versions
# Driver validation stays in #1899's test_seed_dev_model_state.py, not a copy here.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_key", ["forecastops", "avm", "sitescore", "heatzone"])
def test_seed_model_names_round_trip_through_existing_mlflow_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_key: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    model_name = MODEL_SPECS[model_key].model_name
    version = "sim-202612"
    digest = "sha256:" + "b" * 64
    repo = InMemoryLearningHubRepository()
    candidate = replace(
        model_version(version, "snapshot-202612", model_name=model_name),
        stage=ModelStage.DEV,
        aliases=frozenset(),
        monitoring_config={"artifact_sha256": digest},
    )
    sqlite_uri = f"sqlite:///{tmp_path / f'{model_key}.db'}"
    local_adapter = MlflowRegistryAdapter(
        repository=repo,
        tracking_uri=sqlite_uri,
        experiment_name=f"compat-{model_key}",
    )
    with pytest.raises(
        LearningHubRuntimeConfigurationError,
        match="rejects local file or SQLite",
    ):
        local_adapter.validate_production_model_version(candidate)

    # Inject a real SQLite MLflow client; the HTTPS URI only exercises the
    # binding guard offline. This is NOT remote MLflow or workflow validation.
    client = MlflowClient(tracking_uri=sqlite_uri, registry_uri=sqlite_uri)
    remote_bound = MlflowRegistryAdapter(
        repository=repo,
        tracking_uri="https://mlflow.invalid",
        client=client,
        experiment_name=f"compat-{model_key}",
    )
    registered = remote_bound.register_model_version(candidate)
    assert registered.to_dict() == candidate.to_dict()
    assert repo.get_model_version(model_name, version) == registered

    versions = client.search_model_versions(f"name = '{model_name}'")
    assert len(versions) == 1
    raw = client.get_model_version(model_name, versions[0].version)
    assert raw.source == candidate.artifact_uri
    assert raw.current_stage == "None"
    assert raw.status == "READY"
    assert not raw.aliases
    assert raw.tags["oday.model_version.domain_version"] == version
    assert raw.tags["oday.model_version.artifact_sha256"] == digest
    assert raw.tags["oday.model_version.dataset_snapshot_id"] == candidate.dataset_snapshot_id
    assert raw.tags["oday.model_version.source_run_id"] == candidate.run_id
    assert raw.run_id == raw.tags["oday.model_version.mlflow_run_id"]
    remote_bound.validate_production_model_version(registered)


def test_sitescore_1899_and_forecast_specs_share_opening_and_identity_rules_without_forced_pairing() -> None:
    readback = _load_readback_module()
    forecast_spec = readback.forecast_simulated_spec()
    sitescore_spec = readback.sitescore_1899_simulated_spec()

    assert sitescore_spec.merchant_source_id == MERCHANT_SITESCORE
    assert sitescore_spec.store_count == 360
    assert sitescore_spec.opening_baseline_count == 280
    assert sitescore_spec.as_of == datetime(2026, 10, 14, 0, 0, tzinfo=UTC)
    assert forecast_spec.is_comparison_only is False
    assert sitescore_spec.is_comparison_only is True
    with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_ONLY_SPEC"):
        sitescore_spec.to_synthetic_config_kwargs()

    sitescore_tenant = sitescore_spec.tenant_id
    records = [
        _opening_record(
            tenant_id=sitescore_tenant,
            store_id=store_id_for_place(pid),
            opened_on="2026-03-10",
        )
        for pid in readback.expected_store_source_ids(MERCHANT_SITESCORE, 3)
    ]
    validated = readback.validate_simulated_opening_records(MERCHANT_SITESCORE, records)
    assert validated["label"] == "SIMULATED"
    assert validated["record_count"] == 3
    assert validated["snapshot_id"] == str(
        _content_addressed_snapshot_id(MERCHANT_SITESCORE, records)
    )

    with pytest.raises(readback.SimulatedDataValidationError, match="NON_SIMULATED_OPENING_AUTHORITY"):
        readback.validate_simulated_opening_records(
            MERCHANT_SITESCORE,
            [dict(records[0], authority_type="OFFICIAL_REGISTRY")],
        )

    with pytest.raises(readback.SimulatedDataValidationError, match="TENANT_OWNERSHIP_MISMATCH"):
        readback.validate_simulated_opening_records(
            MERCHANT_SITESCORE,
            [dict(records[0], tenant_id=str(forecast_spec.tenant_id))],
        )

    comparison = readback.compare_store_populations(
        forecast_spec,
        readback.expected_store_source_ids(forecast_spec.merchant_source_id, forecast_spec.store_count),
        sitescore_spec,
        readback.expected_store_source_ids(sitescore_spec.merchant_source_id, sitescore_spec.store_count),
    )
    assert comparison["label"] == "SIMULATED"
    assert comparison["forced_pairing_forbidden"] is True
    assert comparison["mappable_count"] == 0
    assert comparison["mappable_stores"] == []
    assert len(comparison["left"]["store_inventory"]) == 10
    assert len(comparison["right"]["store_inventory"]) == 360
    assert all(
        row.get("source_store_id") and row.get("store_id")
        for row in comparison["right"]["store_inventory"]
    )
    assert "DIFFERENT_TENANT_IDENTITY" in comparison["non_mappable_reasons"]
    assert "NO_SHARED_OPENING_SNAPSHOT" in comparison["non_mappable_reasons"]

    with pytest.raises(readback.SimulatedDataValidationError, match="FORCED_PAIRING_FORBIDDEN"):
        readback.compare_store_populations(
            forecast_spec,
            readback.expected_store_source_ids(forecast_spec.merchant_source_id, 2),
            sitescore_spec,
            readback.expected_store_source_ids(sitescore_spec.merchant_source_id, 2),
            allow_forced_pairing=True,
        )


def test_simulated_opening_validation_delegates_to_canonical_store_opening_rules() -> None:
    readback = _load_readback_module()
    sitescore_spec = readback.sitescore_1899_simulated_spec()
    sitescore_tenant = sitescore_spec.tenant_id
    place_ids = readback.expected_store_source_ids(MERCHANT_SITESCORE, 2)
    base_records = [
        _opening_record(
            tenant_id=sitescore_tenant,
            store_id=store_id_for_place(pid),
            opened_on="2026-03-10",
        )
        for pid in place_ids
    ]

    # Empty batch and duplicate store_id fail closed.
    with pytest.raises(readback.SimulatedDataValidationError, match="INVALID_OPENING_RECORD"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [])

    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_OPENING_STORE"):
        readback.validate_simulated_opening_records(
            MERCHANT_SITESCORE, [base_records[0], dict(base_records[0])]
        )

    # Missing opened_on, invalid date, inferred_from_created_at=True, timestamp copy, and unapproved source
    # must all fail via apps.data_platform.store_opening.validate_store_opening_record.
    missing_opened = {k: v for k, v in base_records[0].items() if k != "opened_on"}
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Missing authoritative opened_on date"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [missing_opened])

    invalid_opened = {**base_records[0], "opened_on": "not-a-date"}
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Invalid ISO opening date"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [invalid_opened])

    inferred = {**base_records[0], "inferred_from_created_at": True}
    with pytest.raises(UnauthoritativeStoreOpeningError, match="never be inferred"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [inferred])

    timestamp_copy = {
        **base_records[0],
        "opened_on": "2026-03-10T00:00:00Z",
        "created_at": "2026-03-10T00:00:00Z",
    }
    with pytest.raises(UnauthoritativeStoreOpeningError, match="matches raw created_at"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [timestamp_copy])

    unapproved_source = {**base_records[0], "source_id": "simulated_dev_seed"}
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Unapproved source identity"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, [unapproved_source])

    conflicting_snapshots = [
        {**base_records[0], "snapshot_id": str(uuid.uuid4())},
        {**base_records[1], "snapshot_id": str(uuid.uuid4())},
    ]
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Conflicting snapshot_id"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, conflicting_snapshots)


def test_simulated_opening_snapshot_is_bound_to_content_without_derived_id() -> None:
    readback = _load_readback_module()
    records = [
        _opening_record(
            tenant_id=tenant_id_for_merchant(MERCHANT_SITESCORE),
            store_id=store_id_for_place(pid),
            opened_on="2026-03-10",
        )
        for pid in readback.expected_store_source_ids(MERCHANT_SITESCORE, 2)
    ]
    original = readback.validate_simulated_opening_records(MERCHANT_SITESCORE, records)
    bound = [dict(row, snapshot_id=original["snapshot_id"]) for row in records]
    assert readback.content_addressed_opening_snapshot_id(MERCHANT_SITESCORE, bound) == uuid.UUID(original["snapshot_id"])
    assert readback.validate_simulated_opening_records(MERCHANT_SITESCORE, bound) == original
    bound[0]["opened_on"] = "2026-03-11"
    with pytest.raises(UnauthoritativeStoreOpeningError, match="does not match content"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, bound)


@dataclass(frozen=True)
class Sitescore360OpeningBundle:
    """Unified ODP-SIM-DATA-UNIFIED-001 + #1899@6d0e0d9f1f 360-store source bundle."""

    readback: object
    forecast_spec: object
    sitescore_spec: object
    schedule: tuple[tuple[str, uuid.UUID, date], ...]
    forecast_stores: tuple[tuple[str, uuid.UUID], ...]
    base_360: tuple[dict[str, str], ...]
    snapshot_v1: uuid.UUID
    v1_records: tuple[dict[str, str], ...]
    v1_uri: str
    v1_sha256: str
    v1_byte_length: int
    snapshot_v2: uuid.UUID
    v2_records: tuple[dict[str, str], ...]
    v2_uri: str
    v2_sha256: str
    v2_byte_length: int
    expected_sitescore_inventory: tuple[dict[str, str], ...]
    expected_sitescore_inventory_sha256: str
    expected_forecast_inventory: tuple[dict[str, str], ...]
    expected_forecast_inventory_sha256: str


def compute_v1_opening_binding(
    merchant: str,
    v1_rows: Sequence[dict[str, str]],
) -> tuple[str, str, int]:
    """Hash v1 legacy records in original cursor order, including snapshot_id."""
    payload = json.dumps(list(v1_rows), sort_keys=True).encode("utf-8")
    return (
        f"simulated://seed-dev-data/store-opening/{merchant}/v1",
        hashlib.sha256(payload).hexdigest(),
        len(payload),
    )


def verify_v1_opening_binding(
    bound: tuple[str, str, int] | None,
    merchant: str,
    v1_rows: Sequence[dict[str, str]],
) -> None:
    """Fail closed unless registered v1 metadata matches exact cursor-order bytes."""
    if bound != compute_v1_opening_binding(merchant, v1_rows):
        raise ValueError("legacy SiteScore opening rows do not reproduce the registered snapshot bytes")


def compute_v2_opening_binding(
    merchant: str,
    source_rows: Sequence[dict[str, str]],
) -> tuple[str, str, int]:
    """Hash v2 source rows sorted by store_id without stripping derived snapshot_id."""
    ordered = sorted(source_rows, key=lambda row: row["store_id"])
    payload = json.dumps(ordered, sort_keys=True).encode("utf-8")
    sha = hashlib.sha256(payload).hexdigest()
    return (
        f"simulated://seed-dev-data/store-opening/{merchant}/{sha}",
        sha,
        len(payload),
    )


def verify_v2_opening_binding(
    bound: tuple[str, str, int] | None,
    merchant: str,
    source_rows: Sequence[dict[str, str]],
) -> None:
    """Fail closed unless registered v2 metadata matches sorted source-row bytes."""
    if bound != compute_v2_opening_binding(merchant, source_rows):
        raise ValueError("simulated opening snapshot is missing or differs from the source records")


def reconcile_persisted_store_inventory(
    readback,
    spec,
    persisted_rows: Sequence[tuple[str | None, str]],
) -> tuple[list[str], str]:
    """Compare actual DB readback (source_store_id, store_id) against ODP-SIM-DATA-UNIFIED-001."""
    expected_place_ids = readback.expected_store_source_ids(
        spec.merchant_source_id, spec.store_count
    )
    expected_inventory = readback.build_store_inventory(
        spec.merchant_source_id, expected_place_ids
    )
    expected_sha = readback.sha256_json(expected_inventory)
    expected_pairs = {(row["source_store_id"], row["store_id"]) for row in expected_inventory}

    actual_pairs: list[tuple[str, str]] = []
    for raw_place_id, raw_store_id in persisted_rows:
        place_id = str(raw_place_id or "").strip()
        if not place_id:
            raise ValueError(
                f"persisted store {raw_store_id} for {spec.merchant_source_id} is missing source_store_id"
            )
        actual_pairs.append((place_id, str(raw_store_id)))

    if len(actual_pairs) != len(set(actual_pairs)):
        raise ValueError(f"duplicate persisted stores for {spec.merchant_source_id}")

    actual_pair_set = set(actual_pairs)
    if actual_pair_set != expected_pairs:
        missing = sorted(expected_pairs - actual_pair_set)
        unexpected = sorted(actual_pair_set - expected_pairs)
        raise ValueError(
            f"persisted store inventory mismatch for {spec.merchant_source_id}: "
            f"missing={missing[:3]} unexpected={unexpected[:3]}"
        )

    actual_inventory = readback.build_store_inventory(
        spec.merchant_source_id, [place_id for place_id, _sid in actual_pairs]
    )
    actual_sha = readback.sha256_json(actual_inventory)
    if actual_inventory != expected_inventory or actual_sha != expected_sha:
        raise ValueError(
            f"persisted store inventory digest mismatch for {spec.merchant_source_id}: "
            f"{actual_sha} != {expected_sha}"
        )
    return [row["source_store_id"] for row in actual_inventory], actual_sha


def build_sitescore_360_opening_bundle() -> Sitescore360OpeningBundle:
    """Build deterministic 280->360 source data and exact v1/v2 snapshot bindings."""
    readback = _load_readback_module()
    forecast_spec = readback.forecast_simulated_spec()
    sitescore_spec = readback.sitescore_1899_simulated_spec()
    assert sitescore_spec.opening_start is not None and sitescore_spec.opening_end is not None
    assert sitescore_spec.opening_baseline_count == 280
    assert sitescore_spec.store_count == 360

    span = (sitescore_spec.opening_end - sitescore_spec.opening_start).days
    new_start = min(sitescore_spec.opening_end, sitescore_spec.opening_start + timedelta(days=80))
    span2 = (sitescore_spec.opening_end - new_start).days
    extra_count = sitescore_spec.store_count - sitescore_spec.opening_baseline_count

    schedule_list: list[tuple[str, uuid.UUID, date]] = []
    base_rows: list[dict[str, str]] = []
    for index, place_id in enumerate(
        readback.expected_store_source_ids(MERCHANT_SITESCORE, sitescore_spec.store_count)
    ):
        if index < sitescore_spec.opening_baseline_count:
            opened = sitescore_spec.opening_start + timedelta(
                days=int(index / max(sitescore_spec.opening_baseline_count - 1, 1) * span)
            )
        else:
            opened = new_start + timedelta(
                days=int(
                    (index - sitescore_spec.opening_baseline_count)
                    / max(extra_count - 1, 1)
                    * span2
                )
            )
        store_uuid = store_id_for_place(place_id)
        schedule_list.append((place_id, store_uuid, opened))
        base_rows.append(
            _opening_record(
                tenant_id=sitescore_spec.tenant_id,
                store_id=store_uuid,
                opened_on=opened.isoformat(),
            )
        )

    forecast_places = readback.expected_store_source_ids(
        forecast_spec.merchant_source_id, forecast_spec.store_count
    )
    forecast_stores = tuple((pid, store_id_for_place(pid)) for pid in forecast_places)

    snapshot_v1 = uuid.uuid5(
        uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{MERCHANT_SITESCORE}/v1"
    )
    v1_records = tuple(dict(row, snapshot_id=str(snapshot_v1)) for row in base_rows[:280])
    v1_uri, v1_sha256, v1_byte_length = compute_v1_opening_binding(
        MERCHANT_SITESCORE, v1_records
    )

    v2_uri, v2_sha256, v2_byte_length = compute_v2_opening_binding(
        MERCHANT_SITESCORE, base_rows
    )
    snapshot_v2 = uuid.uuid5(
        uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{MERCHANT_SITESCORE}/{v2_sha256}"
    )
    v2_records = tuple(dict(row, snapshot_id=str(snapshot_v2)) for row in base_rows)

    expected_sitescore_inventory = tuple(
        readback.build_store_inventory(
            MERCHANT_SITESCORE, [pid for pid, _sid, _d in schedule_list]
        )
    )
    expected_sitescore_inventory_sha256 = readback.sha256_json(
        list(expected_sitescore_inventory)
    )
    expected_forecast_inventory = tuple(
        readback.build_store_inventory(forecast_spec.merchant_source_id, forecast_places)
    )
    expected_forecast_inventory_sha256 = readback.sha256_json(
        list(expected_forecast_inventory)
    )

    return Sitescore360OpeningBundle(
        readback=readback,
        forecast_spec=forecast_spec,
        sitescore_spec=sitescore_spec,
        schedule=tuple(schedule_list),
        forecast_stores=forecast_stores,
        base_360=tuple(base_rows),
        snapshot_v1=snapshot_v1,
        v1_records=v1_records,
        v1_uri=v1_uri,
        v1_sha256=v1_sha256,
        v1_byte_length=v1_byte_length,
        snapshot_v2=snapshot_v2,
        v2_records=v2_records,
        v2_uri=v2_uri,
        v2_sha256=v2_sha256,
        v2_byte_length=v2_byte_length,
        expected_sitescore_inventory=expected_sitescore_inventory,
        expected_sitescore_inventory_sha256=expected_sitescore_inventory_sha256,
        expected_forecast_inventory=expected_forecast_inventory,
        expected_forecast_inventory_sha256=expected_forecast_inventory_sha256,
    )


def test_sitescore_280_to_360_reconciliation_640_lineage_and_gap_diagnostics(
    opening_sqlite_conn: sqlite3.Connection,
) -> None:
    bundle = build_sitescore_360_opening_bundle()
    readback = bundle.readback
    forecast_spec = bundle.forecast_spec
    sitescore_spec = bundle.sitescore_spec
    tenant_id = sitescore_spec.tenant_id
    base_360 = list(bundle.base_360)
    store_ids_360 = [sid for _pid, sid, _opened in bundle.schedule]

    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, source_store_id, store_name, opened_on) "
        "VALUES (?, ?, ?, ?, NULL)",
        [
            (str(sid), str(tenant_id), place_id, f"SiteScore {place_id}")
            for place_id, sid, _opened in bundle.schedule
        ],
    )
    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, source_store_id, store_name, opened_on) "
        "VALUES (?, ?, ?, ?, NULL)",
        [
            (str(sid), str(forecast_spec.tenant_id), place_id, f"Forecast {place_id}")
            for place_id, sid in bundle.forecast_stores
        ],
    )
    opening_sqlite_conn.commit()

    connector = StoreOpeningAuthorityConnector(db_conn=opening_sqlite_conn)
    snapshot_v1 = bundle.snapshot_v1
    run_v1 = uuid.uuid5(STORE_OPENING_RUN_NAMESPACE, f"{tenant_id}:{snapshot_v1}")
    v1_records = list(bundle.v1_records)

    assert bundle.v1_byte_length > 1
    assert bundle.v1_sha256 != "1" * 64
    verify_v1_opening_binding(
        (bundle.v1_uri, bundle.v1_sha256, bundle.v1_byte_length),
        MERCHANT_SITESCORE,
        v1_records,
    )

    # 1. Baseline 280-store v1 apply, then simulate pre-#1900 NULL finished_at.
    v1_result = connector.backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids_360[:280],
    )
    assert v1_result.updated_count == 280
    opening_sqlite_conn.execute(
        "UPDATE ingestion_runs SET finished_at = NULL WHERE run_id = ?",
        (str(run_v1),),
    )
    opening_sqlite_conn.commit()

    # Expanding snapshot_v1 or partially replaying unfinished run_v1 fails closed.
    for dry in (True, False):
        with pytest.raises(UnauthoritativeStoreOpeningError, match="membership"):
            connector.backfill(
                snapshot_id=snapshot_v1,
                tenant_id=tenant_id,
                records=[dict(row, snapshot_id=str(snapshot_v1)) for row in base_360],
                eligible_store_ids=store_ids_360,
                dry_run=dry,
            )
    with pytest.raises(UnauthoritativeStoreOpeningError, match="complete legacy ingestion run"):
        connector.backfill(
            snapshot_id=snapshot_v1,
            tenant_id=tenant_id,
            records=v1_records[:279],
            eligible_store_ids=store_ids_360[:279],
        )

    # Settle v1 via exact 280-store replay.
    connector.backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids_360[:280],
    )
    v1_clocks = opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?",
        (str(run_v1),),
    ).fetchone()
    assert v1_clocks[1] is not None and v1_clocks[1] >= v1_clocks[0]

    # 2. Validate content-addressed 360-store snapshot_v2, dry-run, and apply.
    validated = readback.validate_simulated_opening_records(MERCHANT_SITESCORE, base_360)
    assert validated["label"] == "SIMULATED"
    assert validated["record_count"] == 360
    snapshot_v2 = uuid.UUID(validated["snapshot_id"])
    assert snapshot_v2 == bundle.snapshot_v2
    assert validated["content_sha256"] == bundle.v2_sha256
    assert bundle.v2_byte_length > 1
    assert snapshot_v2 == _content_addressed_snapshot_id(MERCHANT_SITESCORE, base_360)
    assert snapshot_v2 != snapshot_v1
    verify_v2_opening_binding(
        (bundle.v2_uri, bundle.v2_sha256, bundle.v2_byte_length),
        MERCHANT_SITESCORE,
        base_360,
    )
    verify_v2_opening_binding(
        (bundle.v2_uri, bundle.v2_sha256, bundle.v2_byte_length),
        MERCHANT_SITESCORE,
        list(reversed(base_360)),
    )
    v2_records = list(bundle.v2_records)

    preview = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids_360,
        dry_run=True,
    )
    assert preview.processed_count == 360
    assert preview.updated_count == 360
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM stores WHERE opened_on IS NOT NULL"
    ).fetchone() == (280,)

    applied = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids_360,
        dry_run=False,
    )
    assert applied.updated_count == 360
    run_v2 = uuid.uuid5(STORE_OPENING_RUN_NAMESPACE, f"{tenant_id}:{snapshot_v2}")
    v2_clocks = opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?",
        (str(run_v2),),
    ).fetchone()
    assert v2_clocks[1] is not None and v2_clocks[1] >= v2_clocks[0]

    # Verify 360/360 provenance and 640-row lineage across v1 (280) + v2 (360).
    persisted_query = """
        SELECT s.source_store_id, s.store_id, s.opened_on, l.opened_on
        FROM stores s
        LEFT JOIN store_opening_authority_lineage l
          ON l.store_id = s.store_id
         AND l.tenant_id = s.tenant_id
         AND l.source_snapshot_id = ?
         AND l.source_id = ?
        WHERE s.tenant_id = ?
        """
    persisted_params = (str(snapshot_v2), SIMULATED_SOURCE_ID, str(tenant_id))
    persisted_rows = opening_sqlite_conn.execute(persisted_query, persisted_params).fetchall()
    assert len(persisted_rows) == 360
    persisted = {store_id: opened for _pid, store_id, opened, _auth in persisted_rows}
    assert all(
        opened == authority and persisted[row["store_id"]] == row["opened_on"]
        for (_pid, _sid, opened, authority), row in zip(
            sorted(persisted_rows, key=lambda r: str(r[0])),
            sorted(
                base_360,
                key=lambda r: next(
                    pid for pid, sid, _d in bundle.schedule if str(sid) == r["store_id"]
                ),
            ),
            strict=True,
        )
    )
    persisted_forecast_rows = opening_sqlite_conn.execute(
        "SELECT source_store_id, store_id FROM stores WHERE tenant_id = ? AND opened_on IS NULL",
        (str(forecast_spec.tenant_id),),
    ).fetchall()
    assert len(persisted_forecast_rows) == 10
    actual_sitescore_place_ids, actual_sitescore_sha = reconcile_persisted_store_inventory(
        readback,
        sitescore_spec,
        [(pid, sid) for pid, sid, _opened, _auth in persisted_rows],
    )
    actual_forecast_place_ids, actual_forecast_sha = reconcile_persisted_store_inventory(
        readback, forecast_spec, persisted_forecast_rows
    )
    assert actual_sitescore_sha == bundle.expected_sitescore_inventory_sha256
    assert actual_forecast_sha == bundle.expected_forecast_inventory_sha256

    # An already-open 361st store is invisible to the engine's default
    # missing-date selection, but must NOT disappear from tenant reconciliation.
    extra_place = f"{MERCHANT_SITESCORE}-STORE-361"
    extra_store = str(store_id_for_place(extra_place))
    opening_sqlite_conn.execute(
        "INSERT INTO stores (store_id, tenant_id, source_store_id, store_name, opened_on) "
        "VALUES (?, ?, ?, 'unexpected extra store', '2024-01-01')",
        (extra_store, str(tenant_id), extra_place),
    )
    opening_sqlite_conn.commit()
    StoreOpeningBackfillEngine(db_conn=opening_sqlite_conn).run_backfill(
        snapshot_id=snapshot_v2, tenant_id=tenant_id, records=v2_records,
    )
    extra_readback = opening_sqlite_conn.execute(persisted_query, persisted_params).fetchall()
    assert len(extra_readback) == 361
    assert next(row for row in extra_readback if row[1] == extra_store)[3] is None
    with pytest.raises(ValueError, match="persisted store inventory mismatch"):
        reconcile_persisted_store_inventory(
            readback, sitescore_spec, [(pid, sid) for pid, sid, *_ in extra_readback],
        )
    opening_sqlite_conn.execute("DELETE FROM stores WHERE store_id = ?", (extra_store,))
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage WHERE source_snapshot_id = ?",
        (str(snapshot_v1),),
    ).fetchone() == (280,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage WHERE source_snapshot_id = ?",
        (str(snapshot_v2),),
    ).fetchone() == (360,)
    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage"
    ).fetchone() == (640,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM canonical_lineage").fetchone() == (640,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (2,)
    assert opening_sqlite_conn.execute(
        "SELECT DISTINCT source_id, authority_type FROM store_opening_authority_lineage"
    ).fetchall() == [(SIMULATED_SOURCE_ID, "SIMULATED_ASSUMPTION")]

    authority_before = opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage ORDER BY source_snapshot_id, store_id"
    ).fetchall()
    canonical_before = opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage ORDER BY source_snapshot_id, canonical_id"
    ).fetchall()

    # Replaying reversed v2 and v1 stays idempotent with identical 640-row lineage & clocks.
    connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=list(reversed(v2_records)),
        eligible_store_ids=store_ids_360,
    )
    connector.backfill(
        snapshot_id=snapshot_v1,
        tenant_id=tenant_id,
        records=v1_records,
        eligible_store_ids=store_ids_360[:280],
    )
    assert opening_sqlite_conn.execute(
        "SELECT * FROM store_opening_authority_lineage ORDER BY source_snapshot_id, store_id"
    ).fetchall() == authority_before
    assert opening_sqlite_conn.execute(
        "SELECT * FROM canonical_lineage ORDER BY source_snapshot_id, canonical_id"
    ).fetchall() == canonical_before
    assert opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?",
        (str(run_v1),),
    ).fetchone() == v1_clocks
    assert opening_sqlite_conn.execute(
        "SELECT started_at, finished_at FROM ingestion_runs WHERE run_id = ?",
        (str(run_v2),),
    ).fetchone() == v2_clocks

    # 3. Cross-version reconciliation & gap diagnostics from actual persisted readback.
    assert sitescore_spec.is_comparison_only is True
    assert sitescore_spec.requires_extended_generator_ref == "#1899@6d0e0d9f1"
    comparison = readback.compare_store_populations(
        forecast_spec,
        actual_forecast_place_ids,
        sitescore_spec,
        actual_sitescore_place_ids,
        require_complete_populations=True,
    )
    assert comparison["populations_complete"] is True
    assert comparison["disjointness_verified"] is True
    assert comparison["forced_pairing_forbidden"] is True
    assert comparison["mappable_count"] == 0
    assert comparison["left"]["dataset_version"] == "sim-unified-v1"
    assert comparison["right"]["dataset_version"] == "sim-unified-v1"
    assert comparison["right"]["config_sha256"] == sitescore_spec.config_sha256()
    assert comparison["left"]["store_inventory_sha256"] == bundle.expected_forecast_inventory_sha256
    assert comparison["right"]["store_inventory_sha256"] == bundle.expected_sitescore_inventory_sha256
    assert "DIFFERENT_TENANT_IDENTITY" in comparison["non_mappable_reasons"]
    assert "NO_SHARED_OPENING_SNAPSHOT" in comparison["non_mappable_reasons"]


def test_sitescore_280_to_360_negative_cases_wrong_tenant_wrong_snapshot_and_date_conflict(
    opening_sqlite_conn: sqlite3.Connection,
) -> None:
    bundle = build_sitescore_360_opening_bundle()
    readback = bundle.readback
    forecast_spec = bundle.forecast_spec
    sitescore_spec = bundle.sitescore_spec
    tenant_id = sitescore_spec.tenant_id
    base_360 = list(bundle.base_360)
    store_ids_360 = [sid for _pid, sid, _opened in bundle.schedule]

    opening_sqlite_conn.executemany(
        "INSERT INTO stores (store_id, tenant_id, source_store_id, store_name, opened_on) "
        "VALUES (?, ?, ?, ?, NULL)",
        [
            (str(sid), str(tenant_id), place_id, f"SiteScore {place_id}")
            for place_id, sid, _opened in bundle.schedule
        ],
    )
    opening_sqlite_conn.commit()

    engine = StoreOpeningBackfillEngine(db_conn=opening_sqlite_conn)
    snapshot_v2 = bundle.snapshot_v2
    v2_records = list(bundle.v2_records)
    engine.run_backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids_360,
    )

    # Wrong tenant: Forecast tenant cannot backfill SiteScore stores.
    wrong_tenant_records = [
        dict(row, tenant_id=str(forecast_spec.tenant_id)) for row in v2_records
    ]
    with pytest.raises(TenantIsolationError, match="belongs to tenant"):
        engine.run_backfill(
            snapshot_id=snapshot_v2,
            tenant_id=forecast_spec.tenant_id,
            records=wrong_tenant_records,
            eligible_store_ids=store_ids_360,
        )

    # Wrong snapshot: content tampering & mismatched record snapshot_id fail closed.
    tampered_content = [dict(row) for row in v2_records]
    tampered_content[0]["opened_on"] = "2026-09-09"
    with pytest.raises(UnauthoritativeStoreOpeningError, match="does not match content"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, tampered_content)

    tampered_note = [dict(row) for row in v2_records]
    tampered_note[0]["provenance_note"] = "tampered provenance note"
    with pytest.raises(UnauthoritativeStoreOpeningError, match="does not match content"):
        readback.validate_simulated_opening_records(MERCHANT_SITESCORE, tampered_note)

    # v1 snapshot binding rejects reordered rows, missing snapshot_id, tampered content, and 1-byte / fake hash.
    expected_v1_bound = (bundle.v1_uri, bundle.v1_sha256, bundle.v1_byte_length)
    for bad_v1_rows in (
        list(reversed(bundle.v1_records)),
        sorted(bundle.v1_records, key=lambda row: row["store_id"]),
        list(bundle.base_360[:280]),
        [{**bundle.v1_records[0], "opened_on": "2026-09-09"}, *bundle.v1_records[1:]],
        [{**bundle.v1_records[0], "provenance_note": "wrong note"}, *bundle.v1_records[1:]],
    ):
        with pytest.raises(ValueError, match="registered snapshot bytes"):
            verify_v1_opening_binding(expected_v1_bound, MERCHANT_SITESCORE, bad_v1_rows)
    for bad_v1_bound in (
        None,
        (bundle.v1_uri, "1" * 64, 1),
        (bundle.v1_uri, bundle.v1_sha256, 1),
        (f"simulated://seed-dev-data/store-opening/{MERCHANT_SITESCORE}/v2", bundle.v1_sha256, bundle.v1_byte_length),
    ):
        with pytest.raises(ValueError, match="registered snapshot bytes"):
            verify_v1_opening_binding(bad_v1_bound, MERCHANT_SITESCORE, bundle.v1_records)

    # v2 snapshot binding rejects derived snapshot_id inclusion, tampered content, and 1-byte / wrong URI.
    expected_v2_bound = (bundle.v2_uri, bundle.v2_sha256, bundle.v2_byte_length)
    for bad_v2_rows in (
        list(bundle.v2_records),
        [{**bundle.base_360[0], "opened_on": "2026-09-09"}, *bundle.base_360[1:]],
        [{**bundle.base_360[0], "provenance_note": "wrong note"}, *bundle.base_360[1:]],
    ):
        with pytest.raises(ValueError, match="differs from the source records"):
            verify_v2_opening_binding(expected_v2_bound, MERCHANT_SITESCORE, bad_v2_rows)
    for bad_v2_bound in (
        None,
        (bundle.v2_uri, bundle.v2_sha256, 1),
        (bundle.v2_uri, "1" * 64, bundle.v2_byte_length),
        (f"simulated://seed-dev-data/store-opening/{MERCHANT_SITESCORE}/wrong", bundle.v2_sha256, bundle.v2_byte_length),
    ):
        with pytest.raises(ValueError, match="differs from the source records"):
            verify_v2_opening_binding(bad_v2_bound, MERCHANT_SITESCORE, bundle.base_360)

    wrong_snapshot = uuid.uuid4()
    mismatched_records = [dict(row) for row in v2_records]
    mismatched_records[-1]["snapshot_id"] = str(wrong_snapshot)
    with pytest.raises(UnauthoritativeStoreOpeningError, match="does not match target snapshot"):
        engine.run_backfill(
            snapshot_id=snapshot_v2,
            tenant_id=tenant_id,
            records=mismatched_records,
            eligible_store_ids=store_ids_360,
        )

    # Opening-date conflict on a new content-addressed snapshot_v3 rolls back cleanly.
    conflicting_base = [dict(row) for row in base_360]
    conflicting_base[-1]["opened_on"] = "2026-09-09"
    snapshot_v3 = _content_addressed_snapshot_id(MERCHANT_SITESCORE, conflicting_base)
    v3_records = [dict(row, snapshot_id=str(snapshot_v3)) for row in conflicting_base]
    with pytest.raises(UnauthoritativeStoreOpeningError, match="Conflicting authoritative opened_on"):
        engine.run_backfill(
            snapshot_id=snapshot_v3,
            tenant_id=tenant_id,
            records=v3_records,
            eligible_store_ids=store_ids_360,
        )

    assert opening_sqlite_conn.execute(
        "SELECT COUNT(*) FROM store_opening_authority_lineage"
    ).fetchone() == (360,)
    assert opening_sqlite_conn.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone() == (1,)

    # Same-count wrong-store ("同筆數錯店") & wrong source-version negative cases.
    persisted_360 = opening_sqlite_conn.execute(
        "SELECT source_store_id, store_id FROM stores WHERE tenant_id = ? ORDER BY source_store_id",
        (str(tenant_id),),
    ).fetchall()
    wrong_store_360 = [
        *persisted_360[:-1],
        (
            f"{MERCHANT_SITESCORE}-STORE-999",
            str(store_id_for_place(f"{MERCHANT_SITESCORE}-STORE-999")),
        ),
    ]
    assert len(wrong_store_360) == 360
    with pytest.raises(ValueError, match="persisted store inventory mismatch"):
        reconcile_persisted_store_inventory(readback, sitescore_spec, wrong_store_360)

    wrong_store_comparison = readback.compare_store_populations(
        forecast_spec,
        [pid for pid, _sid in bundle.forecast_stores],
        sitescore_spec,
        [pid for pid, _sid in wrong_store_360],
        require_complete_populations=True,
    )
    assert wrong_store_comparison["populations_complete"] is True
    assert (
        wrong_store_comparison["right"]["store_inventory_sha256"]
        != bundle.expected_sitescore_inventory_sha256
    )

    cross_tenant_swap = [
        *persisted_360[:-1],
        (bundle.forecast_stores[0][0], str(bundle.forecast_stores[0][1])),
    ]
    assert len(cross_tenant_swap) == 360
    with pytest.raises(ValueError, match="persisted store inventory mismatch"):
        reconcile_persisted_store_inventory(readback, sitescore_spec, cross_tenant_swap)
    conflict_comparison = readback.compare_store_populations(
        forecast_spec,
        [pid for pid, _sid in bundle.forecast_stores],
        sitescore_spec,
        [pid for pid, _sid in cross_tenant_swap],
        require_complete_populations=True,
    )
    assert conflict_comparison["has_identity_conflict"] is True
    assert conflict_comparison["disjointness_verified"] is False
    assert "CROSS_TENANT_IDENTITY_CONFLICT" in conflict_comparison["non_mappable_reasons"]

    drifted_spec = readback.sitescore_1899_simulated_spec(dataset_version="sim-wrong-v999")
    assert drifted_spec.dataset_version != forecast_spec.dataset_version
    assert drifted_spec.config_sha256() != sitescore_spec.config_sha256()


def test_daily_orders_scope_differs_from_sitescore_batch_training_prerequisites() -> None:
    readback = _load_readback_module()
    forecast_spec = readback.forecast_simulated_spec()
    sitescore_spec = readback.sitescore_1899_simulated_spec()

    assert str(forecast_spec.tenant_id) == "d4fe5181-da2c-5438-bd12-230036ea6f59"
    assert sitescore_spec.tenant_id != forecast_spec.tenant_id
    assert MODEL_SPECS["forecastops"].minimum_rows == 90
    assert MODEL_SPECS["sitescore"].relation == "model_ready.candidate_site_view"
    assert MODEL_SPECS["sitescore"].temporal_column == "opened_on"
    assert MODEL_SPECS["sitescore"].minimum_rows == 200
    assert MODEL_SPECS["heatzone"].relation == "model_ready.heatzone_training_view"
    assert MODEL_SPECS["heatzone"].minimum_rows == 200
    assert sitescore_spec.store_count == 360 > MODEL_SPECS["sitescore"].minimum_rows

    # A daily UTC orders tick (as in seed-dev-orders-daily) loads only SourceKind.ORDERS
    # for the Forecast tenant and never backfills dimensions or SiteScore openings.
    place_id = f"{forecast_spec.merchant_source_id}-STORE-001"
    orders_docs = [
        {
            "_id": f"{place_id}-ORD-20261213-01",
            "state": "TRADE_SUCCESS",
            "merchant": forecast_spec.merchant_source_id,
            "place": place_id,
            "amount": 150,
            "currency": "TWD",
            "payment": {"payGateway": "card"},
            "createdAt": datetime(2026, 12, 13, 8, 0, tzinfo=UTC),
            "updatedAt": datetime(2026, 12, 13, 8, 0, tzinfo=UTC),
        }
    ]
    config = _offline_data_plane_config()
    db = _FakeMongoDatabase({"orders": _FakeMongoCollection(orders_docs)})
    store = _MemoryCanonicalStore(_MemoryLookup(forecast_spec.merchant_source_id, [place_id]))
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=db),
        raw_loader=_MemoryRawLoader(),
        canonical_store=store,
    )
    daily_window = BackfillWindow(
        datetime(2026, 12, 13, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
        "2026-12-13__2026-12-14",
    )
    summary = runner.run_partition(SourceKind.ORDERS, daily_window)
    assert summary.status == "SUCCEEDED"
    assert summary.processed_count == 1
    assert store.place_store_ids == set()
    assert store.run_windows == [(SourceKind.ORDERS, "2026-12-13__2026-12-14", daily_window)]


# ---------------------------------------------------------------------------
# Geographic training lineage: raw source types at the service and HTTP callers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_api", [False, True], ids=["service", "http-api"])
def test_geographic_lineage_types_are_refused_by_real_callers_without_traces(
    geographic_row, tmp_path: Path, via_api: bool,  # noqa: F811
) -> None:
    """``geographic_row`` is parametrized over SiteScore and HeatZone."""
    database = tmp_path / "lineage.sqlite3"
    marker = f"postgres:model_ready.{geographic_row['view_name']}:sha256:{'a' * 64}"
    label = next(iter(geographic_row["labels"]))
    rejected = {
        "empty-nested": [[]],
        "boolean": [False],
        "nested-marker": [[marker]],
        "marker-only": [marker],
        "valid-plus-boolean": ["canonical-orders", False],
        "scalar-boolean": False,
    }
    admitted = {
        "single": ({label: 900.0}, ["canonical-orders"]),
        "mixed": ({label: 900.0}, [marker, "canonical-orders", "canonical-place"]),
        "zero-revenue": ({label: 0.0}, ["canonical-orders"]),
    }

    def register(repository, snapshot_id: str, row: dict[str, object]) -> str | None:
        """Submit through the real caller; return the refusal, or None if saved."""
        if not via_api:
            try:
                LearningHubService(
                    repository=repository,
                    registry=MlflowRegistryAdapter(repository, client=Mock(spec=MlflowClient)),
                ).register_dataset_snapshot([row], dataset_snapshot_id=snapshot_id)
            except DatasetSnapshotError as exc:
                return str(exc)
            return None
        response = TestClient(
            create_app(learninghub_repository=repository), headers=auth_headers(Role.MODEL_OWNER),
        ).post("/api/v1/learninghub/dataset-snapshots", json=json.loads(json.dumps(
            {"rows": [row], "dataset_snapshot_id": snapshot_id}, default=datetime.isoformat,
        )))
        if response.status_code == 201:
            return None
        assert response.status_code == 422, response.text
        return str(response.json())

    def persisted() -> dict[str, int]:
        """Training rows per snapshot after a restart, read from storage only."""
        engine = SqliteEngine(database)
        try:
            stored = DurableLearningHubRepository(SqliteDocumentStore(engine))
            return {
                name: snapshot.training_record_count
                for name in (*rejected, *admitted)
                if (snapshot := stored.get_dataset_snapshot(name)) is not None
            }
        finally:
            engine.close()

    engine = SqliteEngine(database)
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
        for name, (labels, sources) in admitted.items():
            row = {**geographic_row, "labels": labels, "source_snapshot_ids": sources}
            assert register(repository, name, row) is None
            saved = repository.get_dataset_snapshot(name)
            assert set(saved.source_snapshot_ids) == set(sources)
            assert saved.records[0].labels == labels
        for name, sources in rejected.items():
            refusal = register(repository, name, {**geographic_row, "source_snapshot_ids": sources})
            assert refusal is not None and "source_snapshot_ids" in refusal, name
    finally:
        engine.close()
    assert persisted() == dict.fromkeys(admitted, 1)


def _held_clock(moment: datetime) -> type[datetime]:
    """A ``datetime`` whose ``now`` is always ``moment``, naive local time without a tz."""

    class _HeldClock(datetime):
        @classmethod
        def now(cls, tz=None):
            held = moment.astimezone(tz)
            return held if tz is not None else held.replace(tzinfo=None)

    return _HeldClock


@contextmanager
def _readback_clock_at(moment: datetime) -> Iterator[None]:
    """Hold every clock that can change a simulated readback result at one moment.

    ``MongoSource`` stamps ``observed_at`` with it, and HeatZone scoring compares the
    cutoff with it to decide on ``future_feature_snapshot_time``, which is part of the
    reconciliation hash. Everything else in the readback runs unmodified.
    """

    held_clock = _held_clock(moment)
    with (
        patch.object(data_platform_source, "datetime", held_clock),
        patch.object(heatzone_scoring, "datetime", held_clock),
    ):
        yield


@contextmanager
def _wall_clock_at(moment: datetime) -> Iterator[None]:
    """Stand in for the host clock under ``_readback_clock_at``.

    It names both modules itself instead of calling ``_readback_clock_at``: a module missing
    there must fall back to this clock, not to the real host time.
    """

    wall_clock = _held_clock(moment)
    with (
        patch.object(data_platform_source, "datetime", wall_clock),
        patch.object(heatzone_scoring, "datetime", wall_clock),
    ):
        yield


def _next_utc_midnight(moment: datetime) -> str:
    return (moment.astimezone(UTC).date() + timedelta(days=1)).isoformat()


_UTC_MIDNIGHT = datetime(2026, 12, 21, tzinfo=UTC)
_CLOCK_TICK = timedelta(microseconds=1)


def _small_simulated_batch(tmp_path: Path, as_of: str):
    """One store with enough history for the 90-day HeatZone window; returns a readback call."""
    from tests.site_economics_fixtures import synthetic_g2_format

    readback = _load_readback_module()
    synthetic, seeder, digests = readback._load_generator(tmp_path / "gen")
    spec = readback.forecast_simulated_spec(
        as_of=as_of, store_count=1, order_history_days=100, seed=20261111
    )
    documents = seeder.bson_documents(
        synthetic.SyntheticDataset(synthetic.SyntheticConfig(**spec.to_synthetic_config_kwargs()))
    )
    events = readback.default_simulated_scenario_events(
        spec,
        [readback._native_source_id(SourceKind.PLACE, doc) for doc in documents[SourceKind.PLACE]],
    )

    def reconcile() -> dict:
        manifest, proof = readback._build_simulated_manifest_receipt_with_proof(
            spec,
            documents,
            generator_digests=digests,
            scenario_events=events,
            filter_future=True,
            replay=True,
        )
        return readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=synthetic_g2_format(),
            canonical_batch_proof=proof,
        )

    return reconcile


@pytest.mark.parametrize(
    ("started_at", "wall_clock_at_rerun"),
    [
        (_UTC_MIDNIGHT - 2 * _CLOCK_TICK, _UTC_MIDNIGHT - _CLOCK_TICK),
        (_UTC_MIDNIGHT - _CLOCK_TICK, _UTC_MIDNIGHT + _CLOCK_TICK),
        (_UTC_MIDNIGHT, _UTC_MIDNIGHT + _CLOCK_TICK),
    ],
    ids=["before-midnight", "crossing-midnight", "after-midnight"],
)
def test_simulated_readback_with_held_clock_is_scored_on_either_side_of_utc_midnight(
    tmp_path: Path, started_at: datetime, wall_clock_at_rerun: datetime
) -> None:
    reconcile = _small_simulated_batch(tmp_path, _next_utc_midnight(started_at))
    # The wall clock moves on between the runs while the readback clock stays held, so leaving
    # either module out of _readback_clock_at fails the crossing case.
    with _wall_clock_at(started_at), _readback_clock_at(started_at):
        first = reconcile()
    with _wall_clock_at(wall_clock_at_rerun), _readback_clock_at(started_at):
        second = reconcile()

    assert first["heatzone"]["status"] == "scored"
    assert first["heatzone"]["exclusion_reasons"] == []
    assert first["heatzone"]["prior_90d_transaction_days"] == 90
    assert first["heatzone"] == second["heatzone"]
    assert first["reconciliation_sha256"] == second["reconciliation_sha256"]


@pytest.mark.parametrize(
    "observed_at",
    [_UTC_MIDNIGHT, _UTC_MIDNIGHT + _CLOCK_TICK],
    ids=["at-cutoff", "after-cutoff"],
)
def test_simulated_readback_observed_at_or_after_cutoff_stays_unmeasured(
    tmp_path: Path, observed_at: datetime
) -> None:
    reconcile = _small_simulated_batch(tmp_path, _UTC_MIDNIGHT.date().isoformat())
    with _readback_clock_at(observed_at):
        heatzone = reconcile()["heatzone"]
    assert data_platform_source.datetime is datetime
    assert heatzone_scoring.datetime is datetime

    assert heatzone["status"] == "unknown_unmeasured"
    assert heatzone["prior_revenue_measured"] is False
    assert heatzone["score"] is None
    assert heatzone["window_90d_covered_days"] == 90
    assert heatzone["exclusion_reasons"] == ["SOURCE_AVAILABLE_AFTER_CUTOFF"]


def test_unified_simulated_cross_module_reconciliation_and_three_cohort_denominators(
    tmp_path: Path,
) -> None:
    from modules.forecastops.domain import FORECASTOPS_FEATURE_SCHEMA_ID
    from tests.site_economics_fixtures import synthetic_g2_format

    readback = _load_readback_module()
    spec = readback.forecast_simulated_spec(store_count=10, order_history_days=30, seed=20261111)
    synthetic, seeder, digests = readback._load_generator(tmp_path / "gen")
    dataset = synthetic.SyntheticDataset(synthetic.SyntheticConfig(**spec.to_synthetic_config_kwargs()))
    documents = seeder.bson_documents(dataset)
    place_ids = [
        readback._native_source_id(SourceKind.PLACE, doc)
        for doc in documents.get(SourceKind.PLACE, [])
    ]
    events = readback.default_simulated_scenario_events(spec, place_ids)
    manifest_1 = readback.build_simulated_manifest_receipt(
        spec,
        documents,
        generator_digests=digests,
        scenario_events=events,
        filter_future=True,
        replay=True,
    )
    manifest_2 = readback.build_simulated_manifest_receipt(
        spec,
        documents,
        generator_digests=digests,
        scenario_events=events,
        filter_future=True,
        replay=True,
    )
    assert manifest_1["manifest_version_sha256"] == manifest_2["manifest_version_sha256"]

    # CLI --mode manifest emits cross_module_reconciliation and cohort_denominators directly,
    # keeping unmeasured inventories explicitly unknown (None), never fabricated 0.
    cli_out = tmp_path / "cli-manifest.json"
    cli_rc = readback.main(
        [
            "--mode",
            "manifest",
            "--as-of",
            "2026-12-02",
            "--stores",
            "10",
            "--order-days",
            "30",
            "--seed",
            "20261111",
            "--include-default-scenarios",
            "--scratch",
            str(tmp_path / "cli-scratch"),
            "--out",
            str(cli_out),
        ]
    )
    assert cli_rc == 0
    cli_payload = json.loads(cli_out.read_text(encoding="utf-8"))
    assert "cross_module_reconciliation" in cli_payload
    assert "cohort_denominators" in cli_payload
    cli_cm = cli_payload["cross_module_reconciliation"]
    assert cli_cm["netplan"]["admission"] == "ADMITTED"
    assert cli_cm["netplan"]["candidate_input"] is not None
    assert cli_cm["financial_reconciliation"]["reconciled"] is True
    assert all(cli_cm["financial_reconciliation"]["checks"].values())
    assert cli_cm["period_grain"] == "MONTHLY"
    assert cli_cm["site_economics"]["financial_basis"]["period_unit"] == "month"
    # Codex 10:08Z supplement (W17): the complete versioned SiteEconomics document survives
    # the run in the written receipt and re-opens for W13 with the same version/as_of/basis.
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics.domain.contracts import SiteEconomicsDocument

    reopened_payload = json.loads(cli_out.read_text(encoding="utf-8"))
    reopened_cm = reopened_payload["cross_module_reconciliation"]
    reopened_doc = readback.read_back_receipt_financial_document(reopened_cm)
    assert reopened_doc.document_id == reopened_cm["run_artifacts"]["economics_document_id"]
    assert reopened_doc.digest == reopened_cm["run_artifacts"]["economics_document_digest"]
    assert reopened_doc.tenant_id == str(spec.tenant_id)
    assert reopened_doc.assumptions.total_equipment_capex > 0
    assert compute_economics_assumptions_sha256(reopened_doc, currency="TWD") == (
        reopened_cm["site_economics"]["financial_basis"]["assumptions_sha256"]
    ) == reopened_cm["netplan"]["financial_basis"]["assumptions_sha256"]
    tampered_receipt_cm = deepcopy(reopened_cm)
    tampered_receipt_cm["run_artifacts"]["economics_document"]["assumptions"][
        "monthly_base_rent"
    ] = 0.0
    with pytest.raises(readback.SimulatedDataValidationError, match="FINANCIAL_DOCUMENT_DIGEST_MISMATCH"):
        readback.read_back_receipt_financial_document(tampered_receipt_cm)
    resealed_receipt_cm = deepcopy(tampered_receipt_cm)
    resealed_doc = SiteEconomicsDocument.from_dict(
        resealed_receipt_cm["run_artifacts"]["economics_document"]
    )
    resealed_receipt_cm["run_artifacts"]["economics_document_digest"] = resealed_doc.digest
    with pytest.raises(readback.SimulatedDataValidationError, match="FINANCIAL_DOCUMENT_VERSION_MISMATCH"):
        readback.read_back_receipt_financial_document(resealed_receipt_cm)
    missing_doc_cm = deepcopy(reopened_cm)
    missing_doc_cm["run_artifacts"].pop("economics_document")
    with pytest.raises(readback.SimulatedDataValidationError, match="FINANCIAL_DOCUMENT_MISSING"):
        readback.read_back_receipt_financial_document(missing_doc_cm)
    assert cli_cm["heatzone"]["manifest_version_sha256"] == cli_payload["manifest_version_sha256"]
    assert cli_cm["heatzone"]["status"] == "unknown_unmeasured"
    assert cli_cm["heatzone"]["prior_revenue_measured"] is False
    # Backfilled on 2026-12-21 for as_of=2026-12-02: real observation_time >= cutoff,
    # so both 28d and 90d revenues and score MUST remain unknown (None).
    assert cli_cm["heatzone"]["window_28d_covered_days"] == 28
    assert cli_cm["heatzone"]["prior_28d_cell_net_revenue"] is None
    assert cli_cm["heatzone"]["window_90d_covered_days"] < 90
    assert cli_cm["heatzone"]["prior_90d_cell_net_revenue"] is None
    assert cli_cm["heatzone"]["score"] is None
    assert "MISSING_90D_CALENDAR_DAYS" in cli_cm["heatzone"]["exclusion_reasons"]
    assert "SOURCE_AVAILABLE_AFTER_CUTOFF" in cli_cm["heatzone"]["exclusion_reasons"]
    cli_cohorts = cli_payload["cohort_denominators"]
    assert cli_cohorts["forecast_transaction_cohort"]["eligible_daily_rows"] is None
    assert cli_cohorts["forecast_transaction_cohort"]["eligible_daily_rows_status"] == "unknown_unmeasured"
    assert cli_cohorts["forecast_transaction_cohort"]["horizon_rows_by_weeks"] == {
        "4": None,
        "8": None,
        "12": None,
        "24": None,
    }
    assert cli_cohorts["sitescore_opening_only_cohort"]["store_count"] == 360
    assert cli_cohorts["sitescore_opening_only_cohort"]["trainable_sample_count"] is None
    assert cli_cohorts["sitescore_opening_only_cohort"]["trainable_sample_status"] == "unknown_unmeasured"
    assert cli_cohorts["sitescore_opening_only_cohort"]["opening_v1_count"] is None
    assert cli_cohorts["sitescore_opening_only_cohort"]["opening_v2_count"] is None
    for model_key in ("forecastops", "sitescore", "heatzone", "avm"):
        entry = cli_cohorts["model_ready_qualified_rows"][model_key]
        assert entry["measurement_status"] == "unknown_unmeasured"
        assert entry["qualified_rows"] is None

    format_spec = synthetic_g2_format()
    target_store_id = str(manifest_1["store_inventory"][0]["store_id"])
    target_tenant_id = str(spec.tenant_id)

    def _fabricated_forecast_rows(
        *,
        tenant_id: str = target_tenant_id,
        store_id: str = target_store_id,
        days: int = 180,
        view_version: str = MODEL_SPECS["forecastops"].expected_view_version,
        dataset_version: str | None = None,
        start_day: date = date(2026, 1, 1),
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for idx in range(days):
            bdate = start_day + timedelta(days=idx)
            fst = datetime.combine(bdate, datetime.min.time(), tzinfo=UTC)
            rev_lag_1 = 69_000.0 + idx * 100.0
            row: dict[str, object] = {
                "view_name": "forecast_training_view",
                "view_version": view_version,
                "entity_id": f"{tenant_id}:{store_id}:{bdate}",
                "date": bdate,
                "feature_snapshot_time": fst,
                "prediction_origin_time": fst + timedelta(microseconds=1),
                "label_maturity_time": fst + timedelta(days=1),
                "source_snapshot_ids": [f"batch-order-{idx:03d}"],
                "tenant_id": tenant_id,
                "store_id": store_id,
                "is_training_eligible": True,
                "daily_net_revenue": rev_lag_1 + 100.0,
                "revenue_lag_1": rev_lag_1,
                "revenue_lag_7": rev_lag_1 - 600.0,
                "rolling_mean_7": rev_lag_1 - 300.0,
                "rolling_mean_28": rev_lag_1 - 1_350.0,
            }
            if dataset_version is not None:
                row["dataset_version"] = dataset_version
            rows.append(row)
        return rows

    # Codex2 Round-2 Finding #1 reproduction: 180 fabricated rows starting 2026-01-01
    # paired with a 30-day 2026-12-02 manifest MUST be rejected.
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="FORECAST_DATE_OUT_OF_BATCH_PERIOD",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_1,
            format_spec=format_spec,
            forecast_daily_rows=_fabricated_forecast_rows(days=180, start_day=date(2026, 1, 1)),
        )

    # True same-batch cross-module check without Forecast (no parallel model-ready builder):
    # 3 stores x 210 days covering 90d HeatZone window, official MONTHLY grain, and strict cohorts.
    pos_spec = readback.forecast_simulated_spec(store_count=3, order_history_days=210, seed=20261111)
    pos_dataset = synthetic.SyntheticDataset(
        synthetic.SyntheticConfig(**pos_spec.to_synthetic_config_kwargs())
    )
    pos_documents = seeder.bson_documents(pos_dataset)
    pos_place_ids = [
        readback._native_source_id(SourceKind.PLACE, doc)
        for doc in pos_documents.get(SourceKind.PLACE, [])
    ]
    pos_events = readback.default_simulated_scenario_events(pos_spec, pos_place_ids)
    pos_manifest_1, pos_proof_1 = readback._build_simulated_manifest_receipt_with_proof(
        pos_spec,
        pos_documents,
        generator_digests=digests,
        scenario_events=pos_events,
        filter_future=True,
        replay=True,
    )
    pos_manifest_2, pos_proof_2 = readback._build_simulated_manifest_receipt_with_proof(
        pos_spec,
        pos_documents,
        generator_digests=digests,
        scenario_events=pos_events,
        filter_future=True,
        replay=True,
    )
    assert pos_manifest_1["manifest_version_sha256"] == pos_manifest_2["manifest_version_sha256"]
    assert pos_proof_1.daily_revenue_proof_sha256 == pos_proof_2.daily_revenue_proof_sha256
    assert pos_proof_1.place_geography_proof_sha256 == pos_proof_2.place_geography_proof_sha256

    pos_tenant_id = str(pos_spec.tenant_id)
    pos_store_ids = sorted(str(entry["store_id"]) for entry in pos_manifest_1["store_inventory"])
    pos_store_id = str(pos_manifest_1["store_inventory"][0]["store_id"])
    measured_inventories = {
        "forecastops": {
            "tenant_id": pos_tenant_id,
            "store_ids": list(pos_store_ids),
            "contract_trainable": True,
            "ready": True,
            "blocked_reason": None,
            "total_row_count": 500 + 28 * 3,
            "eligible_row_count": 500,
            "ineligible_row_count": 28 * 3,
            "unknown_eligibility_row_count": 0,
            "eligible_unlabeled_row_count": 0,
            "labeled_row_count": 500,
        },
        "sitescore": {
            "tenant_id": pos_tenant_id,
            "store_ids": list(pos_store_ids),
            "contract_trainable": True,
            "ready": False,
            "blocked_reason": None,
            "total_row_count": 0,
            "eligible_row_count": 0,
            "ineligible_row_count": 0,
            "unknown_eligibility_row_count": 0,
            "eligible_unlabeled_row_count": 0,
            "labeled_row_count": 0,
        },
        "heatzone": {
            "tenant_id": pos_tenant_id,
            "store_ids": list(pos_store_ids),
            "contract_trainable": True,
            "ready": False,
            "blocked_reason": None,
            "total_row_count": 0,
            "eligible_row_count": 0,
            "ineligible_row_count": 0,
            "unknown_eligibility_row_count": 0,
            "eligible_unlabeled_row_count": 0,
            "labeled_row_count": 0,
        },
        "avm": {
            "tenant_id": pos_tenant_id,
            "store_ids": list(pos_store_ids),
            "contract_trainable": False,
            "ready": False,
            "blocked_reason": "MATURE_REALIZED_TRANSACTION_OUTCOME_RELATION_MISSING",
            "total_row_count": None,
            "eligible_row_count": 0,
            "ineligible_row_count": None,
            "unknown_eligibility_row_count": None,
            "eligible_unlabeled_row_count": None,
            "labeled_row_count": 0,
        },
    }

    rec_1 = readback.build_cross_module_simulated_reconciliation(
        spec=pos_spec,
        manifest=pos_manifest_1,
        format_spec=format_spec,
        canonical_batch_proof=pos_proof_1,
        model_inventories=measured_inventories,
    )
    rec_2 = readback.build_cross_module_simulated_reconciliation(
        spec=pos_spec,
        manifest=pos_manifest_2,
        format_spec=format_spec,
        canonical_batch_proof=pos_proof_2,
        model_inventories=measured_inventories,
    )

    assert rec_1["reconciliation_sha256"] == rec_2["reconciliation_sha256"]
    assert rec_1["market_context_sha256"] == rec_2["market_context_sha256"]
    assert rec_1["period_grain"] == "MONTHLY"
    assert rec_1["site_economics"]["financial_basis"]["period_grain"] == "MONTHLY"
    assert rec_1["site_economics"]["financial_basis"]["period_unit"] == "month"
    assert rec_1["site_economics"]["financial_basis"]["effective_as_of"] == pos_spec.as_of.isoformat()
    assert rec_1["site_economics"]["financial_basis"]["knowledge_as_of"] == pos_spec.as_of.isoformat()
    assert rec_1["site_economics"]["financial_basis"]["assumptions_sha256"] == (
        rec_2["site_economics"]["financial_basis"]["assumptions_sha256"]
    )
    assert rec_1["site_economics"]["metrics"] == rec_2["site_economics"]["metrics"]
    assert rec_1["avm"]["fair_price"] == rec_2["avm"]["fair_price"]
    assert rec_1["sitescore_v3"]["decision"] == rec_2["sitescore_v3"]["decision"]
    assert rec_1["heatzone"] == rec_2["heatzone"]
    # Codex2 Finding #1: 210-day batch for as_of=2026-12-02 observed by unmodified MongoSource
    # on 2026-12-21 has observation_time >= cutoff, so HeatZone MUST stay unknown_unmeasured.
    assert rec_1["heatzone"]["status"] == "unknown_unmeasured"
    assert rec_1["heatzone"]["prior_revenue_measured"] is False
    assert rec_1["heatzone"]["h3_index"] == pos_proof_1.place_geographies[pos_store_id]["h3_res_9"]
    assert rec_1["heatzone"]["window_28d_covered_days"] == 28
    assert rec_1["heatzone"]["window_90d_covered_days"] == 90
    assert rec_1["heatzone"]["prior_28d_cell_net_revenue"] is None
    assert rec_1["heatzone"]["prior_90d_cell_net_revenue"] is None
    assert rec_1["heatzone"]["prior_90d_transaction_days"] is None
    assert rec_1["heatzone"]["score"] is None
    assert "SOURCE_AVAILABLE_AFTER_CUTOFF" in rec_1["heatzone"]["exclusion_reasons"]
    assert rec_1["heatzone"]["manifest_version_sha256"] == pos_manifest_1["manifest_version_sha256"]
    assert rec_1["netplan"]["admission"] == "ADMITTED"
    assert rec_1["netplan"]["candidate_input"] is not None
    assert rec_1["netplan"]["candidate_input"] == rec_2["netplan"]["candidate_input"]
    assert rec_1["financial_reconciliation"]["reconciled"] is True
    assert rec_1["financial_reconciliation"]["economics_netplan_opsboard_reconciled"] is True
    assert rec_1["financial_reconciliation"]["avm_asset_scope_reconciled"] is True
    assert all(rec_1["financial_reconciliation"]["checks"].values())
    assert rec_1["avm"]["perspective_reconciliation"]["asset_scope_status"] == "aligned"
    assert rec_1["avm"]["perspective_reconciliation"]["shared_useful_life_months"] == 84
    assert rec_1["avm"]["perspective_reconciliation"]["carrying_value_pooling_delta"] == 0.0
    assert rec_1["run_artifacts"]["netplan_document_digest"] == (
        rec_1["run_artifacts"]["opsboard_document_digest"]
    )

    # Timely-observed batch (as_of = next 00:00Z after the held clock, so the real MongoSource observes
    # before the cutoff whatever time this test runs): all 90d transactions and geography valid_from
    # are available strictly before cutoff -> scored. The two runs observe one second apart, so they
    # carry different availability receipts and must still reconcile to the same hash.
    timely_observed_at = _UTC_MIDNIGHT - timedelta(hours=12)
    timely_rerun_observed_at = timely_observed_at + timedelta(seconds=1)
    timely_as_of = _next_utc_midnight(timely_observed_at)
    timely_spec = readback.forecast_simulated_spec(
        as_of=timely_as_of,
        store_count=3,
        order_history_days=210,
        seed=20261111,
    )
    timely_dataset = synthetic.SyntheticDataset(
        synthetic.SyntheticConfig(**timely_spec.to_synthetic_config_kwargs())
    )
    timely_documents = seeder.bson_documents(timely_dataset)
    timely_place_ids = [
        readback._native_source_id(SourceKind.PLACE, doc)
        for doc in timely_documents.get(SourceKind.PLACE, [])
    ]
    timely_events = readback.default_simulated_scenario_events(timely_spec, timely_place_ids)
    with _readback_clock_at(timely_observed_at):
        timely_manifest_1, timely_proof_1 = readback._build_simulated_manifest_receipt_with_proof(
            timely_spec,
            timely_documents,
            generator_digests=digests,
            scenario_events=timely_events,
            filter_future=True,
            replay=True,
        )
        timely_rec_1 = readback.build_cross_module_simulated_reconciliation(
            spec=timely_spec,
            manifest=timely_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=timely_proof_1,
        )
    with _readback_clock_at(timely_rerun_observed_at):
        timely_manifest_2, timely_proof_2 = readback._build_simulated_manifest_receipt_with_proof(
            timely_spec,
            timely_documents,
            generator_digests=digests,
            scenario_events=timely_events,
            filter_future=True,
            replay=True,
        )
        timely_rec_2 = readback.build_cross_module_simulated_reconciliation(
            spec=timely_spec,
            manifest=timely_manifest_2,
            format_spec=format_spec,
            canonical_batch_proof=timely_proof_2,
        )
    assert timely_proof_1.daily_ledger_sha256 != timely_proof_2.daily_ledger_sha256
    assert timely_rec_1["reconciliation_sha256"] == timely_rec_2["reconciliation_sha256"]
    assert timely_rec_1["heatzone"]["status"] == "scored"
    assert timely_rec_1["heatzone"]["prior_revenue_measured"] is True
    assert timely_rec_1["heatzone"]["score"] is not None
    assert timely_rec_1["heatzone"]["prior_90d_transaction_days"] == 90
    assert timely_rec_1["heatzone"]["window_28d_covered_days"] == 28
    assert timely_rec_1["heatzone"]["window_90d_covered_days"] == 90

    # Codex round-5 #1: the late 210-day batch keeps manifest, revenue and lineage; only the
    # observation clocks of the H3-window days are rewritten to each day's max_event_time.
    # The canonical ledger receipt covers every admission field, so this is rejected whether
    # or not the proof's own digests are recomputed; late transactions are never scored.
    def _reseal(proof, ledger):
        return replace(
            proof,
            daily_ledger=ledger,
            daily_revenue_proof_sha256=readback._compute_daily_revenue_proof_sha256(ledger),
            daily_ledger_sha256=readback._compute_daily_ledger_sha256(ledger),
        )

    pos_origin = pos_spec.as_of.date()
    pos_window = {pos_origin - timedelta(days=91) + timedelta(days=i) for i in range(90)}
    early_clock_ledger = {k: dict(v) for k, v in pos_proof_1.daily_ledger.items()}
    rewritten_days = 0
    for (_sid, day), entry in early_clock_ledger.items():
        if day in pos_window and entry["h3_res_9"] == rec_1["heatzone"]["h3_index"]:
            entry["max_observation_time"] = entry["max_event_time"]
            rewritten_days += 1
    assert rewritten_days > 0
    for tampered in (
        replace(pos_proof_1, daily_ledger=early_clock_ledger),
        _reseal(pos_proof_1, early_clock_ledger),
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
            readback.build_cross_module_simulated_reconciliation(
                spec=pos_spec,
                manifest=pos_manifest_1,
                format_spec=format_spec,
                canonical_batch_proof=tampered,
                model_inventories=measured_inventories,
            )

    # Transaction volume only (revenue, lineage and clocks untouched) is also rejected.
    volume_ledger = {k: dict(v) for k, v in timely_proof_1.daily_ledger.items()}
    in_window_key = next(
        (sid, day)
        for (sid, day) in volume_ledger
        if timely_spec.as_of.date() - timedelta(days=91)
        <= day
        < timely_spec.as_of.date() - timedelta(days=1)
    )
    volume_ledger[in_window_key]["revenue_transaction_count"] += 1
    with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=timely_spec,
            manifest=timely_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=_reseal(timely_proof_1, volume_ledger),
        )

    # Dropping an availability clock is a tamper too, not a silent unknown.
    missing_obs_ledger = {k: dict(v) for k, v in timely_proof_1.daily_ledger.items()}
    missing_obs_ledger[in_window_key]["max_observation_time"] = None
    for tampered in (
        replace(timely_proof_1, daily_ledger=missing_obs_ledger),
        _reseal(timely_proof_1, missing_obs_ledger),
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
            readback.build_cross_module_simulated_reconciliation(
                spec=timely_spec,
                manifest=timely_manifest_1,
                format_spec=format_spec,
                canonical_batch_proof=tampered,
            )

    # No canonical readback receipt for the clocks: HeatZone stays unknown with a reason
    # (the receipt is run-bound, outside the deterministic manifest version).
    unreceipted_manifest = {
        **timely_manifest_1,
        "reconciliation": {
            k: v
            for k, v in timely_manifest_1["reconciliation"].items()
            if k != "daily_ledger_sha256"
        },
    }
    unreceipted_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=unreceipted_manifest,
        format_spec=format_spec,
        canonical_batch_proof=timely_proof_1,
    )
    assert unreceipted_rec["heatzone"]["status"] == "unknown_unmeasured"
    assert unreceipted_rec["heatzone"]["score"] is None
    assert unreceipted_rec["heatzone"]["prior_90d_cell_net_revenue"] is None
    assert "AVAILABILITY_CLOCK_UNVERIFIED" in unreceipted_rec["heatzone"]["exclusion_reasons"]
    # A receipt from another canonical run (explicit readback receipt) is rejected.
    with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=timely_spec,
            manifest=timely_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=timely_proof_1,
            canonical_daily_ledger_sha256=timely_proof_2.daily_ledger_sha256,
        )

    # Missing geography valid_from also keeps HeatZone unknown_unmeasured.
    timely_store_id = str(timely_manifest_1["store_inventory"][0]["store_id"])
    missing_geo_map = {k: dict(v) for k, v in timely_proof_1.place_geographies.items()}
    missing_geo_map[timely_store_id]["valid_from"] = None
    missing_geo_sha = readback._compute_place_geography_proof_sha256(missing_geo_map)
    missing_geo_rec_dict = {
        **timely_manifest_1["reconciliation"],
        "place_geography_by_store": missing_geo_map,
        "place_geography_proof_sha256": missing_geo_sha,
    }
    missing_geo_core_sha = readback._compute_reconciliation_core_sha256(
        first_utc_order_date=missing_geo_rec_dict["first_utc_order_date"],
        last_utc_order_date=missing_geo_rec_dict["last_utc_order_date"],
        settled_utc_dates_sha256=missing_geo_rec_dict["settled_utc_dates_sha256"],
        daily_revenue_proof_sha256=missing_geo_rec_dict["daily_revenue_proof_sha256"],
        place_geography_proof_sha256=missing_geo_sha,
        snapshot_set_checksum_by_kind=missing_geo_rec_dict["snapshot_set_checksum_by_kind"],
        per_kind_sha256=missing_geo_rec_dict["per_kind_sha256"],
    )
    missing_geo_manifest_core = {
        "schema_version": readback.SIMULATION_SCHEMA_VERSION,
        "config_sha256": timely_spec.config_sha256(),
        "generator": {
            "seed_commit": timely_manifest_1["generator"]["seed_commit"],
            "sha256": timely_manifest_1["generator"]["sha256"],
        },
        "operational_content_sha256": timely_manifest_1["operational_content_sha256"],
        "scenario_content_sha256": timely_manifest_1["scenario_content_sha256"],
        "store_inventory_sha256": readback.sha256_json(timely_manifest_1["store_inventory"]),
        "store_population_comparison_sha256": timely_manifest_1["store_population_comparison_sha256"],
        "per_kind_sha256": dict(timely_manifest_1["per_kind_sha256"]),
        "snapshot_set_checksum_by_kind": dict(timely_manifest_1["snapshot_set_checksum_by_kind"]),
        "excluded_future_documents": timely_manifest_1["excluded_future_documents"],
        "excluded_future_events": timely_manifest_1["excluded_future_events"],
        "reconciliation_core_sha256": missing_geo_core_sha,
    }
    missing_geo_manifest = {
        **timely_manifest_1,
        "reconciliation": missing_geo_rec_dict,
        "reconciliation_core_sha256": missing_geo_core_sha,
        "manifest_version_sha256": readback.sha256_json(missing_geo_manifest_core),
    }
    missing_geo_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=missing_geo_manifest,
        format_spec=format_spec,
        canonical_batch_proof=replace(
            timely_proof_1,
            place_geographies=missing_geo_map,
            place_geography_proof_sha256=missing_geo_sha,
        ),
    )
    assert missing_geo_rec["heatzone"]["status"] == "unknown_unmeasured"
    assert missing_geo_rec["heatzone"]["score"] is None
    assert "AVAILABILITY_CLOCK_MISSING" in missing_geo_rec["heatzone"]["exclusion_reasons"]

    # Codex 10:08Z supplement: a store that moves from cell A to cell B inside the window.
    # Each day is attributed to the geography in effect at its event_time, so cell B never
    # receives pre-move revenue (the old path summed every day under the latest H3).
    def _reseal_batch(manifest, proof, ledger, geographies):
        rev_sha = readback._compute_daily_revenue_proof_sha256(ledger)
        ledger_sha = readback._compute_daily_ledger_sha256(ledger)
        geo_sha = readback._compute_place_geography_proof_sha256(geographies)
        rec = {
            **manifest["reconciliation"],
            "daily_revenue_proof_sha256": rev_sha,
            "daily_ledger_sha256": ledger_sha,
            "place_geography_by_store": geographies,
            "place_geography_proof_sha256": geo_sha,
        }
        core_sha = readback._compute_reconciliation_core_sha256(
            first_utc_order_date=rec["first_utc_order_date"],
            last_utc_order_date=rec["last_utc_order_date"],
            settled_utc_dates_sha256=rec["settled_utc_dates_sha256"],
            daily_revenue_proof_sha256=rev_sha,
            place_geography_proof_sha256=geo_sha,
            snapshot_set_checksum_by_kind=rec["snapshot_set_checksum_by_kind"],
            per_kind_sha256=rec["per_kind_sha256"],
        )
        version_core = {
            "schema_version": readback.SIMULATION_SCHEMA_VERSION,
            "config_sha256": timely_spec.config_sha256(),
            "generator": {
                "seed_commit": manifest["generator"]["seed_commit"],
                "sha256": manifest["generator"]["sha256"],
            },
            "operational_content_sha256": manifest["operational_content_sha256"],
            "scenario_content_sha256": manifest["scenario_content_sha256"],
            "store_inventory_sha256": readback.sha256_json(manifest["store_inventory"]),
            "store_population_comparison_sha256": manifest["store_population_comparison_sha256"],
            "per_kind_sha256": dict(manifest["per_kind_sha256"]),
            "snapshot_set_checksum_by_kind": dict(manifest["snapshot_set_checksum_by_kind"]),
            "excluded_future_documents": manifest["excluded_future_documents"],
            "excluded_future_events": manifest["excluded_future_events"],
            "reconciliation_core_sha256": core_sha,
        }
        return (
            {
                **manifest,
                "reconciliation": rec,
                "reconciliation_core_sha256": core_sha,
                "manifest_version_sha256": readback.sha256_json(version_core),
            },
            replace(
                proof,
                daily_ledger=ledger,
                daily_revenue_proof_sha256=rev_sha,
                daily_ledger_sha256=ledger_sha,
                place_geographies=geographies,
                place_geography_proof_sha256=geo_sha,
            ),
        )

    cell_b = timely_rec_1["heatzone"]["h3_index"]
    cell_a = "89" + "f" * 13
    assert cell_a != cell_b
    timely_origin = timely_spec.as_of.date()
    timely_window = [timely_origin - timedelta(days=91) + timedelta(days=i) for i in range(90)]
    move_day = timely_window[45]
    move_at = datetime.combine(move_day, datetime.min.time(), tzinfo=UTC)
    moved_ledger = {k: dict(v) for k, v in timely_proof_1.daily_ledger.items()}
    for (sid, day), entry in moved_ledger.items():
        if sid != timely_store_id:
            continue
        if day < move_day:
            entry["h3_res_9"] = cell_a
        else:
            entry["h3_res_9"] = cell_b
            entry["h3_valid_from"] = move_at.isoformat()
    moved_geos = {k: dict(v) for k, v in timely_proof_1.place_geographies.items()}
    moved_geos[timely_store_id]["valid_from"] = move_at.isoformat()
    moved_manifest, moved_proof = _reseal_batch(
        timely_manifest_1, timely_proof_1, moved_ledger, moved_geos
    )
    moved_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=moved_manifest,
        format_spec=format_spec,
        canonical_batch_proof=moved_proof,
    )
    expected_cell_b_90d = round(
        sum(
            float(entry["daily_net_revenue"])
            for (sid, day), entry in moved_ledger.items()
            if day in set(timely_window) and entry["h3_res_9"] == cell_b
        ),
        6,
    )
    latest_location_90d = round(
        sum(
            float(entry["daily_net_revenue"])
            for (sid, day), entry in moved_ledger.items()
            if day in set(timely_window)
            and (sid == timely_store_id or entry["h3_res_9"] == cell_b)
        ),
        6,
    )
    assert expected_cell_b_90d < latest_location_90d
    assert moved_rec["heatzone"]["status"] == "scored"
    assert moved_rec["heatzone"]["h3_index"] == cell_b
    assert moved_rec["heatzone"]["prior_90d_cell_net_revenue"] == expected_cell_b_90d
    assert timely_store_id in moved_rec["heatzone"]["attributed_store_ids"]

    # A day whose revenue cannot be attributed to one effective geography stays unknown.
    unresolved_ledger = {k: dict(v) for k, v in moved_ledger.items()}
    unresolved_key = (timely_store_id, move_day)
    assert unresolved_key in unresolved_ledger
    unresolved_ledger[unresolved_key]["h3_res_9"] = None
    unresolved_ledger[unresolved_key]["h3_valid_from"] = None
    unresolved_manifest, unresolved_proof = _reseal_batch(
        timely_manifest_1, timely_proof_1, unresolved_ledger, moved_geos
    )
    unresolved_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=unresolved_manifest,
        format_spec=format_spec,
        canonical_batch_proof=unresolved_proof,
    )
    assert unresolved_rec["heatzone"]["status"] == "unknown_unmeasured"
    assert unresolved_rec["heatzone"]["prior_90d_cell_net_revenue"] is None
    assert "H3_ATTRIBUTION_UNRESOLVED" in unresolved_rec["heatzone"]["exclusion_reasons"]

    # Codex2 Finding #5: _capital_asset_format() includes payment equipment (cost 2468, life 2m,
    # residual 617); AVM MUST include the cost (no silent omission) and explicitly report
    # heterogeneous useful-life pooling delta rather than falsely claiming shared useful life.
    from tests.domain.test_site_economics import _capital_asset_format

    cap_format = _capital_asset_format()
    cap_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=timely_manifest_1,
        format_spec=cap_format,
        canonical_batch_proof=timely_proof_1,
    )
    cap_pr = cap_rec["avm"]["perspective_reconciliation"]
    assert cap_pr["economics_capital_assets_capex"] == 2468.0
    assert cap_pr["economics_equipment_original_cost"] == cap_pr["avm_equipment_original_cost"]
    assert cap_pr["equipment_original_cost_delta"] == 0.0
    assert cap_pr["equipment_salvage_value_delta"] == 0.0
    assert cap_pr["economics_distinct_useful_life_months"] == [2, 84]
    assert cap_pr["useful_life_scope_aligned"] is False
    assert cap_pr["shared_useful_life_months"] is None
    assert cap_pr["carrying_value_pooling_delta"] > 0.0
    assert cap_pr["asset_scope_status"] == "divergent_useful_life_pooled"
    assert any(
        diff.get("asset_id") == "SYNTHETIC-PAYMENT-CONTROLLER"
        for diff in cap_pr["scope_differences"]
    )
    assert cap_rec["financial_reconciliation"]["checks"]["avm_equipment_original_cost_equal"] is True
    assert cap_rec["financial_reconciliation"]["checks"]["avm_equipment_salvage_value_equal"] is True
    assert cap_rec["financial_reconciliation"]["checks"]["avm_useful_life_scope_exact_match"] is False
    assert cap_rec["financial_reconciliation"]["checks"]["avm_carrying_value_pooling_delta_zero"] is False
    assert cap_rec["financial_reconciliation"]["economics_netplan_opsboard_reconciled"] is True
    assert cap_rec["financial_reconciliation"]["avm_asset_scope_reconciled"] is False
    assert cap_rec["financial_reconciliation"]["reconciled"] is False

    # Every module output traces to the exact same dataset_version, manifest, tenant and store.
    assert rec_1["dataset_version"] == "sim-unified-v1"
    assert rec_1["tenant_id"] == pos_tenant_id
    assert rec_1["sitescore_v3"]["manifest_id"] == pos_manifest_1["manifest_version_sha256"]
    assert rec_1["netplan"]["financial_basis"]["source_version"] == "sim-unified-v1"
    assert rec_1["netplan"]["financial_basis"]["assumptions_sha256"] == (
        rec_1["site_economics"]["financial_basis"]["assumptions_sha256"]
    )
    assert rec_1["netplan"]["market_context_sha256"] == rec_1["market_context_sha256"]
    assert rec_1["avm"]["perspective_reconciliation"]["avm_imports_site_economics"] is False

    # Three denominators remain strictly separated:
    # without horizon measurements, forecastops.qualified_rows stays None (NOT daily rows).
    cohorts = rec_1["cohort_denominators"]
    assert cohorts["denominators_kept_distinct"] is True
    assert cohorts["forecast_transaction_cohort"]["store_count"] == 3
    assert cohorts["forecast_transaction_cohort"]["eligible_daily_rows"] == 500
    assert cohorts["forecast_transaction_cohort"]["horizon_measurement_status"] == "unknown_unmeasured"
    assert cohorts["forecast_transaction_cohort"]["eligible_for_sitescore_training"] is False
    assert cohorts["sitescore_opening_only_cohort"]["store_count"] == 360
    assert cohorts["sitescore_opening_only_cohort"]["trainable_sample_count"] is None
    assert cohorts["sitescore_opening_only_cohort"]["trainable_sample_status"] == "unknown_unmeasured"
    assert cohorts["sitescore_opening_only_cohort"]["is_trainable_cohort"] is False
    assert cohorts["model_ready_qualified_rows"]["forecastops"]["qualified_rows"] is None
    assert cohorts["model_ready_qualified_rows"]["forecastops"]["measurement_status"] == "unknown_unmeasured"
    assert "FORECAST_HORIZON_ROWS_UNMEASURED" in cohorts["model_ready_qualified_rows"]["forecastops"]["exclusion_reasons"]
    assert cohorts["model_ready_qualified_rows"]["forecastops"]["labeled_daily_rows"] == 500
    assert cohorts["model_ready_qualified_rows"]["sitescore"]["qualified_rows"] == 0
    assert cohorts["model_ready_qualified_rows"]["sitescore"]["measurement_status"] == "measured"
    assert cohorts["model_ready_qualified_rows"]["sitescore"]["meets_minimum_rows"] is False
    assert cohorts["model_ready_qualified_rows"]["heatzone"]["qualified_rows"] == 0
    assert cohorts["model_ready_qualified_rows"]["avm"]["qualified_rows"] is None
    assert cohorts["model_ready_qualified_rows"]["avm"]["measurement_status"] == "blocked_contract"

    # Outer inventory missing tenant_id or store_ids MUST remain unknown_unmeasured.
    for drop_field in ("tenant_id", "store_ids"):
        partial_inv = {k: v for k, v in measured_inventories["sitescore"].items() if k != drop_field}
        partial_ledger = readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories={**measured_inventories, "sitescore": partial_inv},
        )
        assert partial_ledger["model_ready_qualified_rows"]["sitescore"]["measurement_status"] == "unknown_unmeasured"
        assert partial_ledger["model_ready_qualified_rows"]["sitescore"]["qualified_rows"] is None
        assert "INVENTORY_COHORT_EVIDENCE_MISSING" in partial_ledger["model_ready_qualified_rows"]["sitescore"]["exclusion_reasons"]

    # Wrong store_ids on outer inventory MUST be rejected.
    with pytest.raises(readback.SimulatedDataValidationError, match="INVENTORY_COHORT_MISMATCH"):
        readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories={
                **measured_inventories,
                "sitescore": {**measured_inventories["sitescore"], "store_ids": [str(uuid.uuid4())]},
            },
        )

    # Same-tenant + exact 360-store opening_cohort_evidence IS accepted; missing/cross-tenant/wrong-stores rejected or unknown.
    right_info = pos_manifest_1["store_population_comparison"]["right"]
    right_store_ids = sorted(str(entry["store_id"]) for entry in right_info["store_inventory"])
    same_tenant_ledger = readback.build_cohort_denominator_ledger(
        forecast_spec=pos_spec,
        manifest=pos_manifest_1,
        model_inventories=measured_inventories,
        opening_cohort_evidence={
            "tenant_id": right_info["tenant_id"],
            "merchant_source_id": right_info["merchant_source_id"],
            "store_count": right_info["store_count"],
            "store_ids": right_store_ids,
            "opening_v1_count": 280,
            "opening_v2_count": 360,
            "sitescore_inventory": {
                "tenant_id": right_info["tenant_id"],
                "store_ids": right_store_ids,
                "contract_trainable": True,
                "total_row_count": 0,
                "labeled_row_count": 0,
            },
        },
    )
    assert same_tenant_ledger["sitescore_opening_only_cohort"]["opening_lineage_total"] == 640
    assert same_tenant_ledger["sitescore_opening_only_cohort"]["trainable_sample_status"] == "measured"
    assert same_tenant_ledger["sitescore_opening_only_cohort"]["trainable_sample_count"] == 0
    for drop_field in ("tenant_id", "store_ids"):
        inner_inv = {
            "tenant_id": right_info["tenant_id"],
            "store_ids": right_store_ids,
            "contract_trainable": True,
            "total_row_count": 0,
            "labeled_row_count": 0,
        }
        inner_inv.pop(drop_field)
        inner_missing_ledger = readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories=measured_inventories,
            opening_cohort_evidence={
                "tenant_id": right_info["tenant_id"],
                "merchant_source_id": right_info["merchant_source_id"],
                "store_count": right_info["store_count"],
                "sitescore_inventory": inner_inv,
            },
        )
        assert inner_missing_ledger["sitescore_opening_only_cohort"]["trainable_sample_status"] == "unknown_unmeasured"
        assert inner_missing_ledger["sitescore_opening_only_cohort"]["trainable_sample_count"] is None
    with pytest.raises(readback.SimulatedDataValidationError, match="OPENING_COHORT_EVIDENCE_MISMATCH"):
        readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories=measured_inventories,
            opening_cohort_evidence={
                "tenant_id": pos_tenant_id,
                "merchant_source_id": right_info["merchant_source_id"],
                "store_count": right_info["store_count"],
            },
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="OPENING_COHORT_EVIDENCE_MISMATCH"):
        readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories=measured_inventories,
            opening_cohort_evidence={
                "tenant_id": right_info["tenant_id"],
                "merchant_source_id": right_info["merchant_source_id"],
                "store_count": right_info["store_count"],
                "sitescore_inventory": {
                    "tenant_id": pos_tenant_id,
                    "store_ids": right_store_ids,
                    "contract_trainable": True,
                    "total_row_count": 0,
                    "labeled_row_count": 0,
                },
            },
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="INVENTORY_TENANT_MISMATCH"):
        readback.build_cohort_denominator_ledger(
            forecast_spec=pos_spec,
            manifest=pos_manifest_1,
            model_inventories={
                **measured_inventories,
                "sitescore": {**measured_inventories["sitescore"], "tenant_id": str(uuid.uuid4())},
            },
        )

    # Codex2 Round-3 Finding #2: WITHOUT forecast_loaded, same-store different-seed alt_proof
    # MUST be rejected by the shared manifest<->proof gate BEFORE HeatZone consumes it.
    alt_spec = readback.forecast_simulated_spec(store_count=3, order_history_days=210, seed=20261199)
    alt_dataset = synthetic.SyntheticDataset(
        synthetic.SyntheticConfig(**alt_spec.to_synthetic_config_kwargs())
    )
    alt_documents = seeder.bson_documents(alt_dataset)
    alt_proof = readback.build_simulated_batch_canonical_proof(alt_spec, alt_documents)
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="(BATCH_PROOF_ORDERS_MANIFEST_MISMATCH|BATCH_PROOF_PLACE_MANIFEST_MISMATCH)",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=pos_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=alt_proof,
        )

    # Tampered daily_ledger, tampered place_geographies, and tampered manifest reconciliation MUST fail.
    bad_ledger = {k: dict(v) for k, v in pos_proof_1.daily_ledger.items()}
    first_key = next(iter(bad_ledger))
    bad_ledger[first_key]["daily_net_revenue"] = float(bad_ledger[first_key]["daily_net_revenue"]) + 99.0
    with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=pos_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=replace(pos_proof_1, daily_ledger=bad_ledger),
        )
    bad_geos = {k: dict(v) for k, v in pos_proof_1.place_geographies.items()}
    bad_geos[pos_store_id]["h3_res_9"] = "8928308280fffff"
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="(BATCH_PROOF_CONTENT_MISMATCH|BATCH_PROOF_PLACE_MANIFEST_MISMATCH)",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=pos_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=replace(pos_proof_1, place_geographies=bad_geos),
        )
    tampered_rec_manifest = {
        **pos_manifest_1,
        "reconciliation": {**pos_manifest_1["reconciliation"], "daily_revenue_proof_sha256": "0" * 64},
    }
    with pytest.raises(readback.SimulatedDataValidationError, match="MANIFEST_CONTENT_HASH_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=tampered_rec_manifest,
            format_spec=format_spec,
            canonical_batch_proof=pos_proof_1,
        )

    # Codex2 Finding #2: 30-day batch with forged 90-day settled_utc_dates MUST be rejected.
    manifest_30d, proof_30d = readback._build_simulated_manifest_receipt_with_proof(
        spec,
        documents,
        generator_digests=digests,
        scenario_events=events,
        filter_future=True,
        replay=True,
    )
    forged_90d_dates = frozenset(
        spec.as_of.date() - timedelta(days=i) for i in range(2, 92)
    )
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="BATCH_PROOF_SETTLED_DATES_MISMATCH",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_30d,
            format_spec=format_spec,
            canonical_batch_proof=replace(proof_30d, settled_utc_dates=forged_90d_dates),
        )

    # Codex2 Finding #2: valid manifest WITHOUT reconciliation MUST reject canonical_batch_proof
    # even when daily revenue and its self-reported digest are rewritten together.
    no_rec_manifest = readback.build_simulated_snapshot_manifest(
        pos_spec,
        pos_documents,
        generator_digests=digests,
        scenario_events=pos_events,
        filter_future=True,
    )
    assert "reconciliation" not in no_rec_manifest
    rewritten_ledger = {k: dict(v) for k, v in pos_proof_1.daily_ledger.items()}
    rewritten_ledger[first_key]["daily_net_revenue"] = (
        float(rewritten_ledger[first_key]["daily_net_revenue"]) + 500.0
    )
    rewritten_proof = _reseal(pos_proof_1, rewritten_ledger)
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="MANIFEST_RECONCILIATION_REQUIRED",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=no_rec_manifest,
            format_spec=format_spec,
            canonical_batch_proof=rewritten_proof,
        )
    no_rec_no_proof = readback.build_cross_module_simulated_reconciliation(
        spec=pos_spec,
        manifest=no_rec_manifest,
        format_spec=format_spec,
        canonical_batch_proof=None,
    )
    assert no_rec_no_proof["heatzone"]["status"] == "unknown_unmeasured"
    assert "MANIFEST_RECONCILIATION_MISSING" in no_rec_no_proof["heatzone"]["exclusion_reasons"]
    assert "CANONICAL_BATCH_PROOF_MISSING" in no_rec_no_proof["heatzone"]["exclusion_reasons"]

    # HeatZone counterexamples: out-of-batch settled_utc_dates rejected; legitimate early subset,
    # missing calendar day gap, and cross-tenant proof remain unknown or rejected.
    with pytest.raises(
        readback.SimulatedDataValidationError,
        match="BATCH_PROOF_SETTLED_DATES_MISMATCH",
    ):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=pos_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=replace(
                pos_proof_1,
                settled_utc_dates=frozenset(date(2026, 1, 1) + timedelta(days=i) for i in range(180)),
            ),
        )
    stale_proof = replace(
        timely_proof_1,
        settled_utc_dates=frozenset(
            d
            for d in timely_proof_1.settled_utc_dates
            if d < timely_spec.as_of.date() - timedelta(days=91)
        ),
    )
    stale_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=timely_manifest_1,
        format_spec=format_spec,
        canonical_batch_proof=stale_proof,
    )
    assert stale_rec["heatzone"]["status"] == "unknown_unmeasured"
    assert stale_rec["heatzone"]["prior_revenue_measured"] is False
    assert stale_rec["heatzone"]["prior_90d_cell_net_revenue"] is None
    assert stale_rec["heatzone"]["prior_90d_transaction_days"] is None
    assert stale_rec["heatzone"]["score"] is None
    assert "MISSING_90D_CALENDAR_DAYS" in stale_rec["heatzone"]["exclusion_reasons"]

    gap_day = timely_spec.as_of.date() - timedelta(days=10)
    gapped_proof = replace(
        timely_proof_1,
        settled_utc_dates=timely_proof_1.settled_utc_dates - {gap_day},
    )
    gapped_rec = readback.build_cross_module_simulated_reconciliation(
        spec=timely_spec,
        manifest=timely_manifest_1,
        format_spec=format_spec,
        canonical_batch_proof=gapped_proof,
    )
    assert gapped_rec["heatzone"]["status"] == "unknown_unmeasured"
    assert gapped_rec["heatzone"]["prior_revenue_measured"] is False
    assert gapped_rec["heatzone"]["score"] is None
    assert "MISSING_28D_CALENDAR_DAYS" in gapped_rec["heatzone"]["exclusion_reasons"]
    assert "MISSING_90D_CALENDAR_DAYS" in gapped_rec["heatzone"]["exclusion_reasons"]

    foreign_hz_proof = replace(pos_proof_1, tenant_id=str(uuid.uuid4()))
    with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_TENANT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=pos_spec,
            manifest=pos_manifest_1,
            format_spec=format_spec,
            canonical_batch_proof=foreign_hz_proof,
        )

    # Existing negative guards: future event/row, wrong tenant, foreign store, tampered manifest,
    # manifest/spec mismatch, wrong view/dataset version, and non-SIMULATED manifest fail closed.
    future_event = replace(
        events[0],
        injected_at=spec.as_of + timedelta(days=1),
        effective_from=spec.as_of + timedelta(days=1),
        effective_until=spec.as_of + timedelta(days=2),
    )
    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
        readback.build_simulated_manifest_receipt(
            spec,
            documents,
            generator_digests=digests,
            scenario_events=[future_event],
            filter_future=False,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="NON_SIMULATED_LABEL"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest={**manifest_1, "label": "LIVE"},
            format_spec=format_spec,
        )
    wrong_tenant_manifest = {
        **manifest_1,
        "store_inventory": [
            {**manifest_1["store_inventory"][0], "tenant_id": str(uuid.uuid4())},
            *manifest_1["store_inventory"][1:],
        ],
    }
    with pytest.raises(readback.SimulatedDataValidationError, match="TENANT_OWNERSHIP_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=wrong_tenant_manifest,
            format_spec=format_spec,
        )
    tampered_per_kind = {
        **manifest_1,
        "per_kind_sha256": {**manifest_1["per_kind_sha256"], "orders": "0" * 64},
    }
    with pytest.raises(readback.SimulatedDataValidationError, match="MANIFEST_CONTENT_HASH_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=tampered_per_kind,
            format_spec=format_spec,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="MANIFEST_SPEC_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=replace(spec, dataset_version="sim-other-v2"),
            manifest=manifest_1,
            format_spec=format_spec,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_TENANT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_1,
            format_spec=format_spec,
            forecast_daily_rows=_fabricated_forecast_rows(tenant_id=str(uuid.uuid4()), days=28),
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_STORE_NOT_IN_BATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_1,
            format_spec=format_spec,
            forecast_daily_rows=_fabricated_forecast_rows(store_id=str(uuid.uuid4()), days=28),
        )
    for legacy_view_version in ("forecast-training-view-v1", FORECASTOPS_FEATURE_SCHEMA_ID):
        with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_VIEW_VERSION_MISMATCH"):
            readback.build_cross_module_simulated_reconciliation(
                spec=spec,
                manifest=manifest_1,
                format_spec=format_spec,
                forecast_daily_rows=_fabricated_forecast_rows(view_version=legacy_view_version, days=28),
            )
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_DATASET_VERSION_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_1,
            format_spec=format_spec,
            forecast_daily_rows=_fabricated_forecast_rows(dataset_version="sim-other-v2", days=28),
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_FORECAST_ROW"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest_1,
            format_spec=format_spec,
            forecast_daily_rows=_fabricated_forecast_rows(start_day=spec.as_of.date() + timedelta(days=1), days=28),
        )


def test_forecast_horizon_mid_series_historical_correction_excludes_affected_origins_and_keeps_healthy() -> None:
    from models.model_ready.contracts import DataBounds
    from models.model_ready.storage import LoadedModelReadyRows, ModelReadyDataError
    from modules.learninghub import LearningHubService
    from modules.learninghub.domain.dataset_snapshot import (
        PointInTimeViolation,
        build_dataset_snapshot,
    )
    from product_ops.modeling.forecast_training import (
        HISTORICAL_CORRECTION_EXCLUSION_REASON,
        HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON,
        ForecastHorizonContractError,
        HistoricalCorrectionPolicy,
        expand_forecast_horizon_rows,
        expand_forecast_horizon_samples,
    )
    from product_ops.modeling.release import prepare_model_rows

    def _daily_rows(
        *,
        days: int,
        tenant_id: str = "tenant-live-001",
        store_id: str = "store-live-001",
        source_prefix: str = "orders-live-run",
    ) -> list[dict[str, object]]:
        start = date(2026, 1, 1)
        out: list[dict[str, object]] = []
        for index in range(days):
            business_date = start + timedelta(days=index)
            fst = datetime.combine(business_date, datetime.min.time(), tzinfo=UTC)
            rev_lag_1 = 69_000.0 + index * 1_000.0
            out.append(
                {
                    "view_name": "forecast_training_view",
                    "view_version": MODEL_SPECS["forecastops"].expected_view_version,
                    "entity_id": f"{tenant_id}:{store_id}:{business_date}",
                    "date": business_date,
                    "feature_snapshot_time": fst,
                    "prediction_origin_time": fst + timedelta(microseconds=1),
                    "source_snapshot_ids": [f"{source_prefix}-{index:03d}"],
                    "tenant_id": tenant_id,
                    "store_id": store_id,
                    "is_training_eligible": True,
                    "daily_net_revenue": rev_lag_1 + 1_000.0,
                    "label_maturity_time": fst + timedelta(days=1),
                    "revenue_lag_1": rev_lag_1,
                    "revenue_lag_7": rev_lag_1 - 6_000.0,
                    "rolling_mean_7": rev_lag_1 - 3_000.0,
                    "rolling_mean_28": rev_lag_1 - 13_500.0,
                    # Explicit simulated test-data measurements (not canonical DB measurements).
                    "data_quality_score": 0.95,
                    "confidence": 0.9,
                }
            )
        return out

    corrected_store = _daily_rows(days=210, store_id="store-corrected", source_prefix="corr")
    healthy_store = _daily_rows(days=210, store_id="store-healthy", source_prefix="healthy")
    # Mid-series historical order correction on day 60 at T_corr advances only day 60
    # and the 29 origins (days 60..88) whose 28-day prior feature window contains day 60.
    t_corr = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    corrected_store[60]["label_maturity_time"] = t_corr
    for idx in range(60, 89):
        corrected_store[idx]["feature_snapshot_time"] = t_corr
        corrected_store[idx]["prediction_origin_time"] = t_corr + timedelta(microseconds=1)
    combined = [*corrected_store, *healthy_store]

    result = expand_forecast_horizon_samples(combined)
    assert result.policy is HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
    prior_window_affected_dates = {corrected_store[idx]["date"] for idx in range(60, 89)}
    excluded_prior = [
        s for s in result.excluded_samples if s.reason == HISTORICAL_CORRECTION_EXCLUSION_REASON
    ]
    excluded_outside = [
        s
        for s in result.excluded_samples
        if s.reason == HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON
    ]
    assert len(excluded_prior) > 0
    assert len(excluded_outside) > 0
    assert all(s.store_id == "store-corrected" for s in result.excluded_samples)
    assert all(s.origin_date in prior_window_affected_dates for s in excluded_prior)
    # Day 59's 4-week horizon window contains day 60 (corrected at 9/1 > 3/29 window end).
    assert any(
        s.origin_date == corrected_store[59]["date"] and s.horizon_weeks == 4
        for s in excluded_outside
    )
    # Day 32's 4-week window ends on day 59 (healthy), while its 8-week window covers day 60 (excluded).
    admitted_corrected_pairs = {
        (row["date"], int(row["horizon_weeks"]))
        for row in result.rows
        if row["store_id"] == "store-corrected"
    }
    assert (corrected_store[59]["date"], 4) not in admitted_corrected_pairs
    assert (corrected_store[32]["date"], 4) in admitted_corrected_pairs
    assert (corrected_store[32]["date"], 8) not in admitted_corrected_pairs
    assert any(
        s.origin_date == corrected_store[32]["date"] and s.horizon_weeks == 8
        for s in excluded_outside
    )
    assert (corrected_store[89]["date"], 4) in admitted_corrected_pairs
    assert all(
        row["date"] not in prior_window_affected_dates
        for row in result.rows
        if row["store_id"] == "store-corrected"
    )
    # Every admitted sample stays strictly within the declared PIT horizon window.
    assert all(
        row["feature_snapshot_time"]
        < row["prediction_origin_time"]
        <= row["label_maturity_time"]
        <= row["prediction_origin_time"] + timedelta(weeks=int(row["horizon_weeks"]))
        for row in result.rows
    )
    admitted_healthy = [row for row in result.rows if row["store_id"] == "store-healthy"]
    assert len(admitted_healthy) == len(expand_forecast_horizon_rows(healthy_store))

    summary = result.summary()
    assert summary["policy"] == HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS.value
    assert summary["excluded_count"] == len(result.excluded_samples)
    assert summary["affected_stores"] == ["store-corrected"]
    assert summary["exclusion_reason_counts"] == {
        HISTORICAL_CORRECTION_EXCLUSION_REASON: len(excluded_prior),
        HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON: len(excluded_outside),
    }

    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot exceed declared horizon observation window",
    ):
        expand_forecast_horizon_samples(
            combined,
            historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
        )

    # Label-window-only correction (no prior-window shift) must still fail under FAIL_BATCH.
    outside_only = _daily_rows(days=60, store_id="store-outside-only", source_prefix="oo")
    outside_only[40]["label_maturity_time"] = t_corr
    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot exceed declared horizon observation window",
    ):
        expand_forecast_horizon_samples(
            outside_only,
            historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
        )

    premature = _daily_rows(days=210, store_id="store-premature")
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

    # End-to-end snapshot registration must succeed and preserve healthy rows while excluding index 59 w4.
    snapshot = LearningHubService().register_dataset_snapshot(
        [row.mapping for row in prepared],
        require_training_eligible=True,
    )
    assert snapshot.training_record_count == len(prepared)
    snapshot_entity_ids = {record.entity_id for record in snapshot.records}
    assert not any(
        f":store-corrected:{corrected_store[59]['date'].isoformat()}:w4" in eid
        for eid in snapshot_entity_ids
    )
    assert any(
        f":store-corrected:{corrected_store[32]['date'].isoformat()}:w4" in eid
        for eid in snapshot_entity_ids
    )
    assert any(
        f":store-corrected:{corrected_store[89]['date'].isoformat()}:w4" in eid
        for eid in snapshot_entity_ids
    )
    assert sum(1 for eid in snapshot_entity_ids if ":store-healthy:" in eid) == len(
        admitted_healthy
    )

    # Confirm DatasetSnapshot PIT maturity gate was NOT relaxed.
    sample_59 = {**prepared[0].mapping}
    sample_59["entity_id"] = f"tenant-live-001:store-corrected:{corrected_store[59]['date']}:w4"
    sample_59["feature_snapshot_time"] = corrected_store[59]["feature_snapshot_time"]
    sample_59["prediction_origin_time"] = corrected_store[59]["prediction_origin_time"]
    sample_59["label_maturity_time"] = t_corr
    sample_59["training_as_of_time"] = t_corr
    sample_59["features"] = {**sample_59["features"], "horizon_weeks": 4}
    with pytest.raises(PointInTimeViolation, match="declared horizon observation window"):
        build_dataset_snapshot([sample_59], require_training_eligible=True)

    # Unexplained future feature_snapshot_time/prediction_origin_time (no causal-window
    # maturity shift) must fail closed rather than be silently dropped as a correction.
    unexplained_future = _daily_rows(days=210, store_id="store-future-origin")
    unexplained_future[100]["feature_snapshot_time"] = t_corr
    unexplained_future[100]["prediction_origin_time"] = t_corr + timedelta(microseconds=1)
    with pytest.raises(
        ForecastHorizonContractError,
        match="horizon label maturity cannot precede prediction origin",
    ):
        expand_forecast_horizon_samples(unexplained_future)

    # Uniformly immature rows must still reach prepare_model_rows and fail with training as_of_time.
    all_immature = _daily_rows(days=120, store_id="store-all-immature")
    immature_time = datetime(2026, 8, 2, tzinfo=UTC)
    for row in all_immature:
        row["label_maturity_time"] = immature_time
    immature_loaded = LoadedModelReadyRows(
        rows=tuple(all_immature),
        relation=spec.relation,
        bounds=DataBounds(
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 7, 1, tzinfo=UTC),
            10_000,
        ),
        query_sha256="d" * 64,
        as_of_time=datetime(2026, 8, 1, tzinfo=UTC),
    )
    with pytest.raises(ModelReadyDataError, match="training as_of_time"):
        prepare_model_rows(spec, immature_loaded)


def _patch_prepare_with_simulated_confidence_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    confidence: float = 0.8,
) -> None:
    """Provide explicit simulated test-data confidence for positive PG snapshot tests.

    Asserts the canonical PostgreSQL forecast-training-view-v3 still emits NULL
    for unmeasured confidence and keeps views, storage, prepare_model_rows, and
    simulated_history_readback.py unchanged.
    """
    from product_ops.modeling import release as modeling_release

    real_prepare = modeling_release.prepare_model_rows

    def _prepare_with_fixture(spec, loaded):
        prepared = real_prepare(spec, loaded)
        assert all(row.mapping["confidence"] is None for row in prepared)
        return tuple(
            replace(row, mapping={**row.mapping, "confidence": confidence})
            for row in prepared
        )

    monkeypatch.setattr(modeling_release, "prepare_model_rows", _prepare_with_fixture)


@pytest.mark.requires_live_env
def test_postgresql_mid_series_historical_correction_preserves_healthy_store_and_origin_rows(
    intake_blank_db,
) -> None:
    """Verify real PG16 model-ready load under mid-series order correction preserves healthy rows."""
    from models.model_ready.contracts import DataBounds
    from models.model_ready.storage import PostgresModelReadySource
    from modules.learninghub import LearningHubService
    from modules.learninghub.domain import DatasetQualityAdmissionError
    from product_ops.modeling.forecast_training import (
        HISTORICAL_CORRECTION_EXCLUSION_REASON,
        HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON,
        ForecastHorizonContractError,
        HistoricalCorrectionPolicy,
        expand_forecast_horizon_samples,
    )
    from product_ops.modeling.install_views import ModelReadyViewInstaller
    from product_ops.modeling.release import prepare_model_rows
    from tests.integration.test_model_ready_materialization import (
        _insert_settled_utc_order_run,
        _insert_store_txn,
        _install_forecast_canonical_schema,
        _PsycopgClient,
        _utc_at,
        _uuid,
    )

    tenant_id = _uuid("tenant:hist-corr")
    store_corrected = _uuid("store:hist-corr-a")
    store_healthy = _uuid("store:hist-corr-b")
    start_day = date(2026, 1, 1)
    total_days = 150
    end_day = start_day + timedelta(days=total_days - 1)
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(_utc_at(start_day, 0), _utc_at(end_day + timedelta(days=1), 0), 100_000)

    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        for sid, code in ((store_corrected, "HC-STORE-A"), (store_healthy, "HC-STORE-B")):
            connection.execute(
                """
                INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on, source_store_id)
                VALUES (%s, %s, 'laundry', %s, %s)
                """,
                (sid, tenant_id, date(2025, 1, 1), code),
            )
        runs: dict[date, uuid.UUID] = {}
        txn_ids_a: dict[date, uuid.UUID] = {}
        for offset in range(total_days):
            day = start_day + timedelta(days=offset)
            runs[day] = _insert_settled_utc_order_run(
                connection, day, name_prefix="hc", processed_count=2, valid_loaded=2
            )
            txn_ids_a[day] = _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_corrected,
                run_id=runs[day],
                day=day,
                label=f"hc-a-{offset}",
                net_amount=500.0 + offset,
            )
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_healthy,
                run_id=runs[day],
                day=day,
                label=f"hc-b-{offset}",
                net_amount=400.0 + offset,
            )

        client = _PsycopgClient(connection)
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)

        baseline_loaded = source.load(spec, bounds)
        baseline_exp = expand_forecast_horizon_samples(baseline_loaded.rows)
        assert len(baseline_exp.excluded_samples) == 0
        baseline_healthy_count = sum(
            1 for r in baseline_exp.rows if str(r["store_id"]) == str(store_healthy)
        )

        untouched_day = start_day + timedelta(days=40)
        untouched_clock_before = connection.execute(
            "SELECT observation_time, ingested_at FROM core.transactions WHERE transaction_id = %s",
            (txn_ids_a[untouched_day],),
        ).fetchone()

        corr_day = start_day + timedelta(days=60)
        corr_time = _utc_at(end_day + timedelta(days=2), 12)
        connection.execute(
            "UPDATE core.transactions SET net_amount = net_amount + 1, "
            "observation_time = %s, ingested_at = %s WHERE transaction_id = %s",
            (corr_time, corr_time, txn_ids_a[corr_day]),
        )

        untouched_clock_after = connection.execute(
            "SELECT observation_time, ingested_at FROM core.transactions WHERE transaction_id = %s",
            (txn_ids_a[untouched_day],),
        ).fetchone()
        assert untouched_clock_after == untouched_clock_before

        after_loaded = source.load(spec, bounds)
        after_exp = expand_forecast_horizon_samples(after_loaded.rows)
        assert after_exp.policy is HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
        excluded_reasons = {s.reason for s in after_exp.excluded_samples}
        assert HISTORICAL_CORRECTION_EXCLUSION_REASON in excluded_reasons
        assert HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON in excluded_reasons
        assert all(s.store_id == str(store_corrected) for s in after_exp.excluded_samples)
        assert any(
            s.origin_date == start_day + timedelta(days=59)
            and s.horizon_weeks == 4
            and s.reason == HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON
            for s in after_exp.excluded_samples
        )
        after_healthy_count = sum(
            1 for r in after_exp.rows if str(r["store_id"]) == str(store_healthy)
        )
        assert after_healthy_count == baseline_healthy_count
        assert all(
            row["feature_snapshot_time"]
            < row["prediction_origin_time"]
            < row["label_maturity_time"]
            <= row["prediction_origin_time"] + timedelta(weeks=int(row["horizon_weeks"]))
            for row in after_exp.rows
        )
        snapshot_as_of = max(r["label_maturity_time"] for r in after_exp.rows)
        assert all(row["confidence"] is None for row in after_loaded.rows)
        unmeasured_prepared = prepare_model_rows(spec, replace(after_loaded, as_of_time=snapshot_as_of))
        assert len(unmeasured_prepared) == len(after_exp.rows)
        assert all(row.mapping["confidence"] is None for row in unmeasured_prepared)
        with pytest.raises(DatasetQualityAdmissionError, match="missing quality fields: confidence"):
            LearningHubService().register_dataset_snapshot(
                [row.mapping for row in unmeasured_prepared],
                require_training_eligible=True,
            )
        # Explicit simulated test-data measurement for the positive admission check;
        # canonical forecast-training-view-v3 intentionally outputs NULL confidence.
        measured_after_loaded = replace(
            after_loaded,
            rows=tuple({**row, "confidence": 0.8} for row in after_loaded.rows),
            as_of_time=snapshot_as_of,
        )
        prepared = prepare_model_rows(spec, measured_after_loaded)
        assert len(prepared) == len(after_exp.rows)
        snapshot = LearningHubService().register_dataset_snapshot(
            [row.mapping for row in prepared],
            require_training_eligible=True,
        )
        assert snapshot.training_record_count == len(prepared)
        snap_ids = {record.entity_id for record in snapshot.records}
        assert sum(1 for eid in snap_ids if f":{store_healthy}:" in eid) == baseline_healthy_count
        assert any(
            f":{store_corrected}:{(start_day + timedelta(days=32)).isoformat()}:w4" in eid
            for eid in snap_ids
        )
        assert any(
            f":{store_corrected}:{(start_day + timedelta(days=89)).isoformat()}:w4" in eid
            for eid in snap_ids
        )
        assert not any(
            f":{store_corrected}:{(start_day + timedelta(days=59)).isoformat()}:w4" in eid
            for eid in snap_ids
        )

        # Windowed bounds (Codex2 Round-3 Finding #1): bounds.start = start_day + 61 days
        # excludes the corrected day (offset 60) from loaded rows. The formal PG view MUST
        # carry prior_feature_maturity_time so healthy store & unaffected post-window origins
        # still register cleanly while unexplained future clocks and maturity violations fail.
        window_start = start_day + timedelta(days=61)
        windowed_bounds = DataBounds(
            _utc_at(window_start, 0), _utc_at(end_day + timedelta(days=1), 0), 100_000
        )
        windowed_loaded = source.load(spec, windowed_bounds)
        assert all(row.get("prior_feature_maturity_time") is not None for row in windowed_loaded.rows)
        assert not any(row["date"] == corr_day for row in windowed_loaded.rows)
        windowed_exp = expand_forecast_horizon_samples(windowed_loaded.rows)
        assert windowed_exp.policy is HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
        assert any(
            s.store_id == str(store_corrected)
            and s.reason == HISTORICAL_CORRECTION_EXCLUSION_REASON
            for s in windowed_exp.excluded_samples
        )
        windowed_healthy_expected = sum(
            1
            for r in windowed_exp.rows
            if str(r["store_id"]) == str(store_healthy)
        )
        assert windowed_healthy_expected > 0
        windowed_as_of = max(r["label_maturity_time"] for r in windowed_exp.rows)
        assert all(row["confidence"] is None for row in windowed_loaded.rows)
        # Explicit simulated test-data measurement for the positive windowed check.
        measured_windowed_loaded = replace(
            windowed_loaded,
            rows=tuple({**row, "confidence": 0.8} for row in windowed_loaded.rows),
            as_of_time=windowed_as_of,
        )
        windowed_prepared = prepare_model_rows(spec, measured_windowed_loaded)
        windowed_snapshot = LearningHubService().register_dataset_snapshot(
            [row.mapping for row in windowed_prepared],
            require_training_eligible=True,
        )
        windowed_snap_ids = {record.entity_id for record in windowed_snapshot.records}
        assert (
            sum(1 for eid in windowed_snap_ids if f":{store_healthy}:" in eid)
            == windowed_healthy_expected
        )
        assert any(
            f":{store_corrected}:{(start_day + timedelta(days=89)).isoformat()}:w4" in eid
            for eid in windowed_snap_ids
        )
        assert not any(
            f":{store_corrected}:{(start_day + timedelta(days=61)).isoformat()}:w4" in eid
            for eid in windowed_snap_ids
        )

        # Forged prior_feature_maturity_time or unexplained future clock MUST fail closed.
        forged_prior_rows = [dict(r) for r in windowed_loaded.rows]
        target_idx = next(
            i
            for i, r in enumerate(forged_prior_rows)
            if str(r["store_id"]) == str(store_corrected) and r["date"] == window_start
        )
        forged_prior_rows[target_idx]["prior_feature_maturity_time"] = _utc_at(window_start, 0)
        with pytest.raises(
            ForecastHorizonContractError,
            match="horizon label maturity cannot precede prediction origin",
        ):
            expand_forecast_horizon_samples(forged_prior_rows)

        late_prior_rows = [dict(r) for r in windowed_loaded.rows]
        late_prior_rows[target_idx]["prior_feature_maturity_time"] = corr_time + timedelta(days=1)
        with pytest.raises(
            ForecastHorizonContractError,
            match="feature_snapshot_time cannot precede prior_feature_maturity_time",
        ):
            expand_forecast_horizon_samples(late_prior_rows)

        future_clock_rows = [dict(r) for r in windowed_loaded.rows]
        future_clock_rows[target_idx]["feature_snapshot_time"] = corr_time + timedelta(days=1)
        future_clock_rows[target_idx]["prediction_origin_time"] = corr_time + timedelta(days=1, microseconds=1)
        with pytest.raises(
            ForecastHorizonContractError,
            match="horizon label maturity cannot precede prediction origin",
        ):
            expand_forecast_horizon_samples(future_clock_rows)

        # Verify raw PG16 inventory without tenant/store identity stays unknown_unmeasured,
        # and properly scoped inventory separates measured 0 vs blocked_contract vs unmeasured horizon.
        readback = _load_readback_module()
        raw_pg_inventories = {
            model_key: source.inventory(MODEL_SPECS[model_key]).to_dict()
            for model_key in ("forecastops", "sitescore", "heatzone", "avm")
        }
        assert raw_pg_inventories["forecastops"]["contract_trainable"] is True
        assert raw_pg_inventories["forecastops"]["labeled_row_count"] > 0
        assert raw_pg_inventories["sitescore"]["contract_trainable"] is True
        assert raw_pg_inventories["sitescore"]["total_row_count"] is not None
        assert raw_pg_inventories["heatzone"]["contract_trainable"] is True
        assert raw_pg_inventories["heatzone"]["total_row_count"] is not None
        assert raw_pg_inventories["avm"]["contract_trainable"] is False
        sim_spec_2 = readback.forecast_simulated_spec(store_count=2, order_history_days=30)
        hc_store_ids = sorted([str(store_corrected), str(store_healthy)])
        hc_manifest = {
            "manifest_version_sha256": "a" * 64,
            "store_inventory": [
                {"store_id": sid, "tenant_id": str(sim_spec_2.tenant_id)}
                for sid in hc_store_ids
            ],
            "per_kind_counts": {},
        }
        unscoped_ledger = readback.build_cohort_denominator_ledger(
            forecast_spec=sim_spec_2,
            manifest=hc_manifest,
            model_inventories=raw_pg_inventories,
        )
        for model_key in ("forecastops", "sitescore", "heatzone", "avm"):
            assert unscoped_ledger["model_ready_qualified_rows"][model_key]["measurement_status"] == "unknown_unmeasured"
            assert unscoped_ledger["model_ready_qualified_rows"][model_key]["qualified_rows"] is None
        scoped_pg_inventories = {
            model_key: {
                **inv,
                "tenant_id": str(sim_spec_2.tenant_id),
                "store_ids": list(hc_store_ids),
            }
            for model_key, inv in raw_pg_inventories.items()
        }
        pg_ledger = readback.build_cohort_denominator_ledger(
            forecast_spec=sim_spec_2,
            manifest=hc_manifest,
            model_inventories=scoped_pg_inventories,
        )
        assert pg_ledger["model_ready_qualified_rows"]["forecastops"]["measurement_status"] == "unknown_unmeasured"
        assert pg_ledger["model_ready_qualified_rows"]["forecastops"]["qualified_rows"] is None
        assert pg_ledger["model_ready_qualified_rows"]["sitescore"]["measurement_status"] == "measured"
        assert pg_ledger["model_ready_qualified_rows"]["sitescore"]["qualified_rows"] == 0
        assert pg_ledger["model_ready_qualified_rows"]["heatzone"]["measurement_status"] == "measured"
        assert pg_ledger["model_ready_qualified_rows"]["heatzone"]["qualified_rows"] == 0
        assert pg_ledger["model_ready_qualified_rows"]["avm"]["measurement_status"] == "blocked_contract"
        assert pg_ledger["model_ready_qualified_rows"]["avm"]["qualified_rows"] is None

        # Future observation_time > CURRENT_TIMESTAMP in PG MUST mark prior_feature_maturity_time
        # ineligible with PRIOR_FEATURE_NOT_MATURE.
        with connection.transaction(force_rollback=True):
            db_now = connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
            future_obs = db_now + timedelta(days=2)
            connection.execute(
                "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
                "WHERE transaction_id = %s",
                (future_obs, future_obs, txn_ids_a[corr_day]),
            )
            immature_row = client.query_one(
                "SELECT is_training_eligible, exclusion_reason FROM model_ready.forecast_training_view "
                "WHERE tenant_id = ? AND store_id = ? AND date = ?",
                (tenant_id, store_corrected, window_start),
            )
            assert immature_row is not None
            assert immature_row["is_training_eligible"] is False
            assert immature_row["exclusion_reason"] == "PRIOR_FEATURE_NOT_MATURE"

        with pytest.raises(
            ForecastHorizonContractError,
            match="horizon label maturity cannot exceed declared horizon observation window",
        ):
            expand_forecast_horizon_samples(
                after_loaded.rows,
                historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
            )


@pytest.mark.requires_live_env
def test_postgresql_forecast_historical_correction_exact_maturity_boundary_reaches_temporal_split(
    intake_blank_db,
) -> None:
    """Codex2 Finding #3: label_maturity_time == prediction_origin_time excluded and healthy store reaches temporal split."""
    from models.model_ready.contracts import MODEL_SPECS, DataBounds
    from models.model_ready.storage import PostgresModelReadySource
    from product_ops.modeling.forecast_training import (
        HISTORICAL_CORRECTION_EXCLUSION_REASON,
        ForecastHorizonContractError,
        HistoricalCorrectionPolicy,
        expand_forecast_horizon_samples,
    )
    from product_ops.modeling.install_views import ModelReadyViewInstaller
    from product_ops.modeling.release import _temporal_split, prepare_model_rows
    from tests.integration.test_model_ready_materialization import (
        _insert_settled_utc_order_run,
        _insert_store_txn,
        _install_forecast_canonical_schema,
        _PsycopgClient,
        _utc_at,
        _uuid,
    )

    tenant_id = _uuid("tenant:hist-corr-eq")
    store_corrected = _uuid("store:hist-corr-eq-a")
    store_healthy = _uuid("store:hist-corr-eq-b")
    start_day = date(2026, 1, 1)
    total_days = 150
    end_day = start_day + timedelta(days=total_days - 1)
    spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(_utc_at(start_day, 0), _utc_at(end_day + timedelta(days=1), 0), 100_000)

    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        for sid, code in ((store_corrected, "HCEQ-A"), (store_healthy, "HCEQ-B")):
            connection.execute(
                """
                INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on, source_store_id)
                VALUES (%s, %s, 'laundry', %s, %s)
                """,
                (sid, tenant_id, date(2025, 1, 1), code),
            )
        runs: dict[date, uuid.UUID] = {}
        txn_ids_a: dict[date, uuid.UUID] = {}
        for offset in range(total_days):
            day = start_day + timedelta(days=offset)
            runs[day] = _insert_settled_utc_order_run(
                connection, day, name_prefix="hceq", processed_count=2, valid_loaded=2
            )
            txn_ids_a[day] = _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_corrected,
                run_id=runs[day],
                day=day,
                label=f"hceq-a-{offset}",
                net_amount=500.0 + offset,
            )
            _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_healthy,
                run_id=runs[day],
                day=day,
                label=f"hceq-b-{offset}",
                net_amount=400.0 + offset,
            )

        # Exact Codex2 counterexample: correct offset 90 with corr_time = start_day + 132d 00:02Z - 1us,
        # making offset 104's 4-week prediction_origin_time == label_maturity_time.
        corr_day = start_day + timedelta(days=90)
        corr_time = (
            datetime.combine(start_day + timedelta(days=132), datetime.min.time(), tzinfo=UTC)
            + timedelta(minutes=2)
            - timedelta(microseconds=1)
        )
        connection.execute(
            "UPDATE core.transactions SET net_amount = net_amount + 1, "
            "observation_time = %s, ingested_at = %s WHERE transaction_id = %s",
            (corr_time, corr_time, txn_ids_a[corr_day]),
        )

        client = _PsycopgClient(connection)
        ModelReadyViewInstaller(client).install()
        source = PostgresModelReadySource(client)
        loaded = source.load(spec, bounds)

        origin_104 = start_day + timedelta(days=104)
        row_104 = next(
            r for r in loaded.rows if str(r["store_id"]) == str(store_corrected) and r["date"] == origin_104
        )
        window_104_maturity = max(
            r["label_maturity_time"]
            for r in loaded.rows
            if str(r["store_id"]) == str(store_corrected)
            and origin_104 <= r["date"] < origin_104 + timedelta(days=28)
        )
        assert row_104["prediction_origin_time"] == window_104_maturity

        expanded = expand_forecast_horizon_samples(loaded.rows)
        assert any(
            s.store_id == str(store_corrected)
            and s.origin_date == origin_104
            and s.horizon_weeks == 4
            and s.reason == HISTORICAL_CORRECTION_EXCLUSION_REASON
            for s in expanded.excluded_samples
        )
        assert all(
            row["feature_snapshot_time"]
            < row["prediction_origin_time"]
            < row["label_maturity_time"]
            <= row["prediction_origin_time"] + timedelta(weeks=int(row["horizon_weeks"]))
            for row in expanded.rows
        )

        with pytest.raises(
            ForecastHorizonContractError,
            match="horizon label maturity cannot exceed declared horizon observation window",
        ):
            expand_forecast_horizon_samples(
                loaded.rows,
                historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
            )

        rows_from_104 = [
            r
            for r in loaded.rows
            if str(r["store_id"]) == str(store_corrected) and r["date"] >= origin_104
        ]
        with pytest.raises(
            ForecastHorizonContractError,
            match="horizon label maturity cannot precede prediction origin",
        ):
            expand_forecast_horizon_samples(
                rows_from_104,
                historical_correction_policy=HistoricalCorrectionPolicy.FAIL_BATCH,
            )

        snapshot_as_of = max(r["label_maturity_time"] for r in expanded.rows)
        prepared = prepare_model_rows(spec, replace(loaded, as_of_time=snapshot_as_of))
        training_rows, holdout_rows = _temporal_split(prepared, holdout_fraction=0.2)
        assert len(training_rows) >= 2
        assert len(holdout_rows) >= 1
        assert any(f":{store_healthy}:" in str(row.mapping["entity_id"]) for row in training_rows)
        assert any(f":{store_healthy}:" in str(row.mapping["entity_id"]) for row in holdout_rows)


@pytest.mark.requires_live_env
def test_postgresql_readback_cli_cross_module_snapshot_reuse_and_rerun_idempotency(
    intake_blank_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full PG16 readback reuses persisted DatasetSnapshot ID, scores HeatZone, and separates cohorts."""
    import argparse

    with intake_blank_db.connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Readback CLI canonical migrations require PostGIS; bundled pgserver lacks it")

    readback = _load_readback_module()
    # Explicit simulated test-data confidence for positive snapshot reuse and rerun
    # idempotency; NULL confidence refusal is verified in companion PostgreSQL cases.
    _patch_prepare_with_simulated_confidence_fixture(monkeypatch)
    args = argparse.Namespace(
        as_of="2026-12-02",
        stores=3,
        order_days=210,
        seed=20261111,
        dataset_version="sim-unified-v1",
        include_default_scenarios=True,
        verify_rerun=True,
        admin_dsn=intake_blank_db.url(),
        scratch=str(tmp_path / "pg-readback-scratch"),
    )
    receipt = readback.run(args)
    assert readback.readback_receipt_failures(receipt, verify_rerun=True) == []
    cm = receipt["cross_module_reconciliation"]
    assert cm["forecast"]["dataset_snapshot_id"] == receipt["dataset_snapshot"]["dataset_snapshot_id"]
    assert cm["forecast"]["snapshot_reused_from_persisted_readback"] is True
    assert receipt["rerun_idempotency"]["idempotent"] is True
    assert cm["heatzone"]["status"] == "unknown_unmeasured"
    assert cm["heatzone"]["prior_revenue_measured"] is False
    assert cm["heatzone"]["score"] is None
    assert "SOURCE_AVAILABLE_AFTER_CUTOFF" in cm["heatzone"]["exclusion_reasons"]
    assert cm["netplan"]["admission"] == "ADMITTED"
    assert cm["netplan"]["candidate_input"] is not None
    assert cm["financial_reconciliation"]["reconciled"] is True
    assert all(cm["financial_reconciliation"]["checks"].values())
    cohorts = receipt["cohort_denominators"]
    assert cohorts["forecast_transaction_cohort"]["store_count"] == 3
    assert cohorts["sitescore_opening_only_cohort"]["store_count"] == 360
    assert cohorts["sitescore_opening_only_cohort"]["trainable_sample_count"] is None
    assert cohorts["sitescore_opening_only_cohort"]["trainable_sample_status"] == "unknown_unmeasured"
    for hw in ("4", "8", "12", "24"):
        assert cohorts["forecast_transaction_cohort"]["horizon_rows_by_weeks"][hw] > 0


@pytest.mark.requires_live_env
def test_postgresql_snapshot_record_content_and_lag_tamper_rejected(
    intake_blank_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex2 Round-3 Finding #3 via real PG16 view/load (no parallel model-ready builder)."""
    import contextlib
    import io
    from types import SimpleNamespace
    from unittest import mock

    import psycopg

    from apps.data_platform.config import DataPlaneConfig
    from apps.data_platform.dlt_runtime import RawLoadResult
    from apps.data_platform.pipeline import DataPlaneRunner
    from apps.data_platform.source import MongoSource
    from apps.data_platform.store import PsycopgCanonicalStore
    from models.model_ready.contracts import DataBounds
    from modules.learninghub.domain import DatasetQualityAdmissionError
    from product_ops.data_platform import backfill
    from tests.site_economics_fixtures import synthetic_g2_format

    with intake_blank_db.connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'postgis'"
        ).fetchone():
            pytest.skip("Full canonical migrations require PostGIS; bundled pgserver lacks it")

    readback = _load_readback_module()
    scratch = tmp_path / "pg-r3-scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    synthetic, seeder, digests = readback._load_generator(scratch)
    spec = readback.forecast_simulated_spec(
        as_of="2026-12-02", store_count=3, order_history_days=210, seed=20261111
    )
    dataset = synthetic.SyntheticDataset(
        synthetic.SyntheticConfig(**spec.to_synthetic_config_kwargs())
    )
    documents = seeder.bson_documents(dataset)
    orders = documents[SourceKind.ORDERS]
    place_ids = [
        readback._native_source_id(SourceKind.PLACE, doc)
        for doc in documents.get(SourceKind.PLACE, [])
    ]
    raw_events = readback.default_simulated_scenario_events(spec, place_ids)
    effective_events, _ = readback.filter_point_in_time_events(raw_events, spec.as_of)
    manifest, _ = readback._build_simulated_manifest_receipt_with_proof(
        spec,
        documents,
        generator_digests=digests,
        scenario_events=effective_events,
        filter_future=True,
        replay=True,
    )

    params = psycopg.conninfo.conninfo_to_dict(intake_blank_db.url())
    with psycopg.connect(**params) as connection:
        migrations = Path("infra/db/migrations")
        for name in (
            "000001_baseline_canonical_schema.sql",
            "000002_data_domain_canonical_entities.sql",
        ):
            connection.execute((migrations / name).read_text(encoding="utf-8"))
        connection.execute("CREATE SCHEMA fongniao_raw")
        for kind in (*readback.REFERENCE_KINDS, SourceKind.ORDERS):
            connection.execute(
                f"CREATE TABLE fongniao_raw.raw_{kind.value} "
                "(source_snapshot_id TEXT PRIMARY KEY, content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL)"
            )

    config = DataPlaneConfig(
        mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
        postgres_dsn="postgresql://simulated@sql.example/oday",
        batch_size=5000,
        max_records_per_run=250_000,
    )
    store = PsycopgCanonicalStore(config, connection_factory=lambda: psycopg.connect(**params))
    store.install()

    def land_raw(kind: SourceKind, envelopes: object) -> RawLoadResult:
        with psycopg.connect(**params) as connection:
            for envelope in envelopes:  # type: ignore[attr-defined]
                connection.execute(
                    f"INSERT INTO fongniao_raw.raw_{kind.value} VALUES (%s, %s, %s) "
                    "ON CONFLICT (source_snapshot_id) DO UPDATE SET "
                    "run_id = EXCLUDED.run_id, content_sha256 = EXCLUDED.content_sha256",
                    (envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id),
                )
        return RawLoadResult(kind, len(envelopes), ())  # type: ignore[arg-type]

    database = readback._Database(
        {kind.value: readback._Collection(documents[kind]) for kind in (*readback.REFERENCE_KINDS, SourceKind.ORDERS)}
    )
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=database),
        raw_loader=SimpleNamespace(load=land_raw),
        canonical_store=store,
    )
    order_days = sorted({readback._taipei_day(o["createdAt"]) for o in orders})
    utc_days = sorted({o["createdAt"].astimezone(UTC).date() for o in orders})
    first_day, last_day = order_days[0], order_days[-1]
    first_utc_day, last_utc_day = utc_days[0], utc_days[-1]
    start = datetime.combine(first_day, datetime.min.time(), tzinfo=readback.ORDERS_BUSINESS_TIMEZONE)
    end = datetime.combine(last_day + timedelta(days=2), datetime.min.time(), tzinfo=readback.ORDERS_BUSINESS_TIMEZONE)
    with (
        mock.patch.object(DataPlaneConfig, "from_env", classmethod(lambda cls, environment=None: config)),
        mock.patch.object(DataPlaneRunner, "from_env", classmethod(lambda cls: runner)),
    ):
        for kinds, window_start, window_end in (
            (readback.REFERENCE_KINDS, spec.as_of - timedelta(days=1), spec.as_of),
            ((SourceKind.ORDERS,), start, end),
        ):
            argv: list[str] = []
            for kind in kinds:
                argv += ["--kind", kind.value]
            argv += [
                "--start", window_start.astimezone(UTC).isoformat(),
                "--end", window_end.astimezone(UTC).isoformat(),
                "--partition-days", "1",
                "--max-partitions", str(max(400, len(order_days) + 5)),
            ]
            with contextlib.redirect_stdout(io.StringIO()):
                assert backfill.main(argv) == 0

    bounds = DataBounds(
        datetime.combine(first_utc_day, datetime.min.time(), tzinfo=UTC),
        datetime.combine(last_utc_day + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
        100_000,
    )
    with pytest.raises(DatasetQualityAdmissionError, match="missing quality fields: confidence"):
        readback._collect_readback_state(
            params=params,
            spec=spec,
            model_spec=MODEL_SPECS["forecastops"],
            bounds=bounds,
            first_utc_day=first_utc_day,
            last_utc_day=last_utc_day,
            expected_orders=len(orders),
            scenario_events=effective_events,
            snapshot_db_path=scratch / "snap-unmeasured.sqlite3",
            snapshot_run_id="pg-r3-unmeasured",
        )
    _patch_prepare_with_simulated_confidence_fixture(monkeypatch)
    capture: dict[str, object] = {}
    state = readback._collect_readback_state(
        params=params,
        spec=spec,
        model_spec=MODEL_SPECS["forecastops"],
        bounds=bounds,
        first_utc_day=first_utc_day,
        last_utc_day=last_utc_day,
        expected_orders=len(orders),
        scenario_events=effective_events,
        snapshot_db_path=scratch / "snap.sqlite3",
        snapshot_run_id="pg-r3-tamper",
        out_loaded_rows=capture,
    )
    loaded = capture["loaded"]
    snapshot = capture["dataset_snapshot"]
    proof = capture["canonical_batch_proof"]
    as_of_time = capture["as_of_time"]
    format_spec = synthetic_g2_format()

    # Positive reuse succeeds via real PG16 view/load.
    ok_rec = readback.build_cross_module_simulated_reconciliation(
        spec=spec,
        manifest=manifest,
        format_spec=format_spec,
        forecast_loaded=loaded,
        forecast_dataset_snapshot=snapshot,
        canonical_batch_proof=proof,
        canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
        forecast_as_of_time=as_of_time,
        model_inventories=state["model_inventories"],
    )
    assert ok_rec["forecast"]["snapshot_reused_from_persisted_readback"] is True
    assert ok_rec["forecast"]["dataset_snapshot_id"] == snapshot.dataset_snapshot_id
    # The PG ledger's content digest matches the manifest, but its observation clocks were
    # read back by this PG run: another canonical run's receipt cannot vouch for them.
    assert proof.daily_revenue_proof_sha256 == manifest["reconciliation"]["daily_revenue_proof_sha256"]
    assert proof.daily_ledger_sha256 != manifest["reconciliation"]["daily_ledger_sha256"]
    with pytest.raises(readback.SimulatedDataValidationError, match="BATCH_PROOF_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=loaded,
            forecast_dataset_snapshot=snapshot,
            canonical_batch_proof=proof,
            forecast_as_of_time=as_of_time,
            model_inventories=state["model_inventories"],
        )

    # Exact Codex2 Round-3 Finding #3 reproduction: keep snapshot & proof, only bump revenue_lag_1 + 99.
    tampered_lag_rows = [dict(r) for r in loaded.rows]
    tampered_lag_rows[0]["revenue_lag_1"] = float(tampered_lag_rows[0]["revenue_lag_1"]) + 99.0
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=replace(loaded, rows=tuple(tampered_lag_rows)),
            forecast_dataset_snapshot=snapshot,
            canonical_batch_proof=proof,
            canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
            forecast_as_of_time=as_of_time,
        )

    # Same snapshot ID with mutated record feature, label, or label_maturity_time MUST be rejected.
    rec_0 = snapshot.records[0]
    label_name = MODEL_SPECS["forecastops"].label_name
    for mutated_rec in (
        replace(rec_0, features={**dict(rec_0.features), "revenue_lag_1": float(rec_0.features["revenue_lag_1"]) + 99.0}),
        replace(rec_0, labels={**dict(rec_0.labels), label_name: float(rec_0.labels[label_name]) + 99.0}),
        replace(rec_0, label_maturity_time=rec_0.label_maturity_time + timedelta(seconds=1)),
    ):
        tampered_snapshot = replace(snapshot, records=(mutated_rec, *snapshot.records[1:]))
        with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_SNAPSHOT_MISMATCH"):
            readback.build_cross_module_simulated_reconciliation(
                spec=spec,
                manifest=manifest,
                format_spec=format_spec,
                forecast_loaded=loaded,
                forecast_dataset_snapshot=tampered_snapshot,
                canonical_batch_proof=proof,
                canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
                forecast_as_of_time=as_of_time,
            )

    # Tampered daily_net_revenue, tampered source_snapshot_ids, missing proof, and wrong snapshot ID.
    tampered_rev_rows = [dict(r) for r in loaded.rows]
    tampered_rev_rows[0]["daily_net_revenue"] = float(tampered_rev_rows[0]["daily_net_revenue"]) + 99.0
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_CONTENT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=replace(loaded, rows=tuple(tampered_rev_rows)),
            canonical_batch_proof=proof,
            canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
            forecast_as_of_time=as_of_time,
        )
    tampered_snap_rows = [dict(r) for r in loaded.rows]
    tampered_snap_rows[0]["source_snapshot_ids"] = ["forged-snapshot-id"]
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_SOURCE_SNAPSHOT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=replace(loaded, rows=tuple(tampered_snap_rows)),
            canonical_batch_proof=proof,
            canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
            forecast_as_of_time=as_of_time,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_CANONICAL_PROOF_REQUIRED"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=loaded,
            canonical_batch_proof=None,
            forecast_as_of_time=as_of_time,
        )
    wrong_snapshot = replace(snapshot, dataset_snapshot_id="ds_0000000000000000")
    with pytest.raises(readback.SimulatedDataValidationError, match="FORECAST_SNAPSHOT_MISMATCH"):
        readback.build_cross_module_simulated_reconciliation(
            spec=spec,
            manifest=manifest,
            format_spec=format_spec,
            forecast_loaded=loaded,
            forecast_dataset_snapshot=wrong_snapshot,
            canonical_batch_proof=proof,
            canonical_daily_ledger_sha256=state["canonical_daily_ledger"]["daily_ledger_sha256"],
            forecast_as_of_time=as_of_time,
        )


def test_canonical_daily_ledger_digest_covers_every_admission_field_and_event_time_h3() -> None:
    """One field list drives the ledger, both digests and HeatZone admission reads."""
    readback = _load_readback_module()
    fields = readback.CANONICAL_DAILY_LEDGER_FIELDS
    for required in ("max_observation_time", "max_event_time", "revenue_transaction_count"):
        assert required in fields
    assert set(readback.CANONICAL_DAILY_LEDGER_CONTENT_FIELDS) | set(
        readback.CANONICAL_DAILY_LEDGER_RUN_CLOCK_FIELDS
    ) == set(fields)

    def _txn(store_id: str, day: date, hour: int, amount: str, *, status: str = "succeeded"):
        event = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=hour)
        return {
            "store_id": store_id,
            "utc_date": day,
            "event_time": event,
            "observation_time": event + timedelta(days=19),
            "status": status,
            "currency": "TWD",
            "net_amount": amount,
            "source_snapshot_id": f"snap-{store_id}-{day.isoformat()}-{hour}",
        }

    day_1, day_2, day_3 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)
    move_at = datetime(2026, 9, 2, 12, tzinfo=UTC)
    history = {
        "s-move": [
            {"h3_res_9": "cell-b", "valid_from": move_at, "source_snapshot_id": "geo-2"},
            {
                "h3_res_9": "cell-a",
                "valid_from": datetime(2026, 1, 1, tzinfo=UTC),
                "source_snapshot_id": "geo-1",
            },
        ],
    }
    ledger = readback._build_canonical_daily_ledger(
        [
            _txn("s-move", day_1, 9, "100"),
            _txn("s-move", day_2, 9, "50"),
            _txn("s-move", day_2, 15, "70"),
            _txn("s-move", day_3, 9, "30"),
            _txn("s-move", day_3, 10, "999", status="failed"),
            _txn("s-late", day_3, 9, "40"),
        ],
        history,
    )
    assert all(tuple(entry) == fields for entry in ledger.values())
    # Pre-move day stays in cell A, post-move day in cell B; the move day mixes both cells.
    assert ledger[("s-move", day_1)]["h3_res_9"] == "cell-a"
    assert ledger[("s-move", day_3)]["h3_res_9"] == "cell-b"
    assert ledger[("s-move", day_3)]["h3_valid_from"] == move_at.isoformat()
    assert ledger[("s-move", day_3)]["revenue_transaction_count"] == 1
    assert ledger[("s-move", day_2)]["h3_res_9"] is None
    assert ledger[("s-move", day_2)]["revenue_transaction_count"] == 2
    # No geography version in effect at event_time: unattributed, not guessed.
    assert ledger[("s-late", day_3)]["h3_res_9"] is None
    # Failed transactions still advance the observation clock but not revenue/volume.
    assert ledger[("s-move", day_3)]["max_observation_time"] == datetime.combine(
        day_3, datetime.min.time(), tzinfo=UTC
    ) + timedelta(hours=10, days=19)

    base_full = readback._compute_daily_ledger_sha256(ledger)
    base_content = readback._compute_daily_revenue_proof_sha256(ledger)
    key = ("s-move", day_3)
    perturbations = {
        "daily_net_revenue": 31.0,
        "revenue_transaction_count": 2,
        "source_snapshot_ids": ("snap-other",),
        "h3_res_9": "cell-c",
        "h3_valid_from": (move_at - timedelta(hours=1)).isoformat(),
        "max_event_time": ledger[key]["max_event_time"] + timedelta(microseconds=1),
        "max_observation_time": ledger[key]["max_event_time"],
    }
    assert set(perturbations) == set(fields)
    for name, value in perturbations.items():
        perturbed = {k: dict(v) for k, v in ledger.items()}
        perturbed[key][name] = value
        assert readback._daily_ledger_admission_view(perturbed[key])[name] == value
        assert readback._compute_daily_ledger_sha256(perturbed) != base_full, name
        content_changed = readback._compute_daily_revenue_proof_sha256(perturbed) != base_content
        assert content_changed is (name in readback.CANONICAL_DAILY_LEDGER_CONTENT_FIELDS), name
        missing = {k: dict(v) for k, v in ledger.items()}
        missing[key][name] = None
        assert readback._compute_daily_ledger_sha256(missing) != base_full, name
    # Same content rebuilt from the same transactions is identical (replay idempotent).
    assert readback._compute_daily_ledger_sha256(
        readback._build_canonical_daily_ledger(
            [
                _txn("s-move", day_1, 9, "100"),
                _txn("s-move", day_2, 9, "50"),
                _txn("s-move", day_2, 15, "70"),
                _txn("s-move", day_3, 9, "30"),
                _txn("s-move", day_3, 10, "999", status="failed"),
                _txn("s-late", day_3, 9, "40"),
            ],
            history,
        )
    ) == base_full


@pytest.mark.requires_live_env
def test_postgresql_readback_reports_zero_admitted_rows_with_affected_origin_receipts(
    intake_blank_db,
    tmp_path: Path,
) -> None:
    """Codex round-5 #3: one store, 56 consecutive days, the only complete 4-week window
    holds one order corrected after that window. Training stays refused, but the existing
    readback path still emits zero admitted rows plus the affected-origin/reason receipts."""
    from models.model_ready.contracts import DataBounds
    from product_ops.modeling.forecast_training import (
        HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON,
        ForecastHorizonContractError,
        expand_forecast_horizon_rows,
    )
    from product_ops.modeling.install_views import ModelReadyViewInstaller
    from tests.integration.test_model_ready_materialization import (
        _insert_settled_utc_order_run,
        _insert_store_txn,
        _install_forecast_canonical_schema,
        _PsycopgClient,
        _utc_at,
        _uuid,
    )

    readback = _load_readback_module()
    spec = readback.forecast_simulated_spec(store_count=1, order_history_days=56, seed=20261111)
    tenant_id = uuid.UUID(str(spec.tenant_id))
    store_id = _uuid("store:zero-row-correction")
    start_day = date(2026, 1, 1)
    total_days = 56
    end_day = start_day + timedelta(days=total_days - 1)
    model_spec = MODEL_SPECS["forecastops"]
    bounds = DataBounds(_utc_at(start_day, 0), _utc_at(end_day + timedelta(days=1), 0), 100_000)

    with intake_blank_db.connect() as connection:
        _install_forecast_canonical_schema(connection)
        connection.execute(
            "ALTER TABLE data_plane.canonical_lineage ADD COLUMN content_sha256 TEXT"
        )
        connection.execute(
            """
            INSERT INTO core.stores (store_id, tenant_id, store_format_code, opened_on, source_store_id)
            VALUES (%s, %s, 'laundry', %s, 'ZR-STORE')
            """,
            (store_id, tenant_id, date(2025, 1, 1)),
        )
        txn_ids: dict[date, uuid.UUID] = {}
        for offset in range(total_days):
            day = start_day + timedelta(days=offset)
            run_id = _insert_settled_utc_order_run(connection, day, name_prefix="zr")
            txn_ids[day] = _insert_store_txn(
                connection,
                tenant_id=tenant_id,
                store_id=store_id,
                run_id=run_id,
                day=day,
                label=f"zr-{offset}",
                net_amount=300.0 + offset,
            )
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET content_sha256 = md5(source_id)"
        )
        ModelReadyViewInstaller(_PsycopgClient(connection)).install()
        # One order inside the only complete 4-week window is corrected after the window.
        corr_time = _utc_at(end_day + timedelta(days=3), 12)
        connection.execute(
            "UPDATE core.transactions SET net_amount = net_amount + 1, "
            "observation_time = %s, ingested_at = %s WHERE transaction_id = %s",
            (corr_time, corr_time, txn_ids[start_day + timedelta(days=40)]),
        )

    params = {**intake_blank_db.server.admin_params, "dbname": intake_blank_db.dbname}
    capture: dict[str, object] = {}
    state = readback._collect_readback_state(
        params=params,
        spec=spec,
        model_spec=model_spec,
        bounds=bounds,
        first_utc_day=start_day,
        last_utc_day=end_day,
        expected_orders=total_days,
        scenario_events=(),
        snapshot_db_path=tmp_path / "zero-row-snapshot.db",
        snapshot_run_id="zero-row-readback",
        out_loaded_rows=capture,
    )
    contract = state["training_contract"]
    assert contract["status"] == "loaded"
    assert contract["daily_rows"] > 0
    assert contract["horizon_rows"] == 0
    assert contract["training_rejection_reason"] == (
        "horizon label maturity cannot exceed declared horizon observation window"
    )
    assert contract["excluded_horizon_sample_count"] >= 1
    assert contract["excluded_horizon_reason_counts"] == {
        HISTORICAL_CORRECTION_OUTSIDE_HORIZON_REASON: contract["excluded_horizon_sample_count"]
    }
    affected = contract["excluded_horizon_samples"]
    assert {s["store_id"] for s in affected} == {str(store_id)}
    assert any(s["horizon_weeks"] == 4 for s in affected)
    assert contract["affected_origin_dates"] == sorted({s["origin_date"] for s in affected})
    # Maturity threshold unchanged: every excluded label matures after its horizon window.
    for sample in affected:
        assert datetime.fromisoformat(sample["label_maturity_time"]) > datetime.fromisoformat(
            sample["prediction_origin_time"]
        ) + timedelta(weeks=sample["horizon_weeks"])
    assert state["dataset_snapshot"]["status"] == "not_materialized"
    assert state["dataset_snapshot"]["admitted_horizon_rows"] == 0
    assert state["dataset_snapshot"]["training_rejection_reason"] == contract[
        "training_rejection_reason"
    ]
    assert "dataset_snapshot" not in capture
    # The training entry still refuses the batch with the same reason.
    with pytest.raises(ForecastHorizonContractError, match="cannot exceed declared horizon"):
        expand_forecast_horizon_rows(capture["rows"])
    assert state["canonical_daily_ledger"]["fields"] == list(
        readback.CANONICAL_DAILY_LEDGER_FIELDS
    )
