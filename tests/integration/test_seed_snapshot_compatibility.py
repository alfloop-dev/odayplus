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
import json
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import nullcontext
from copy import copy
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mlflow.tracking import MlflowClient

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
from apps.data_platform.serialization import aggregate_checksum
from apps.data_platform.source import SNAPSHOT_SOURCE_KINDS, MongoSource
from apps.data_platform.store_opening import (
    STORE_OPENING_RUN_NAMESPACE,
    StoreOpeningBackfillEngine,
    UnauthoritativeStoreOpeningError,
)
from models.shared_ml.registry import ModelStage
from models.shared_ml.validation import ValidationRun, ValidationStatus
from modules.external_data.connectors.store_opening import StoreOpeningAuthorityConnector
from modules.learninghub import InMemoryLearningHubRepository, MlflowRegistryAdapter
from modules.learninghub.infrastructure.mlflow_adapter import (
    LearningHubRuntimeConfigurationError,
)
from product_ops.data_platform.backfill import BACKFILL_RECEIPT_PREFIX
from product_ops.data_platform.backfill import main as backfill_main
from product_ops.modeling.release import MODEL_SPECS
from tests.integration._learninghub_fixtures import model_card, model_version

MERCHANT_SITESCORE = "ODP-DEMO-SITESCORE-001"
SIMULATED_SOURCE_ID = "store_opening_authority"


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


def _content_addressed_snapshot_id(
    merchant: str, records: Sequence[dict[str, str]]
) -> uuid.UUID:
    """Derive #1899's order-independent content-addressed opening snapshot UUID."""
    ordered = sorted(records, key=lambda row: row["store_id"])
    payload = json.dumps(ordered, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return uuid.uuid5(uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant}/{digest}")


def _opening_record(
    *,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
    opened_on: str,
    snapshot_id: uuid.UUID | None = None,
    source_id: str = SIMULATED_SOURCE_ID,
    authority_type: str = "SIMULATED_ASSUMPTION",
) -> dict[str, str]:
    record: dict[str, str] = {
        "source_id": source_id,
        "tenant_id": str(tenant_id),
        "store_id": str(store_id),
        "opened_on": opened_on,
        "authority_type": authority_type,
        "provenance_note": "SIMULATED per owner decision 2026-12-01; offline compat test.",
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

    # Apply expanded content-addressed snapshot.
    applied = connector.backfill(
        snapshot_id=snapshot_v2,
        tenant_id=tenant_id,
        records=v2_records,
        eligible_store_ids=store_ids,
        dry_run=False,
    )
    assert applied.updated_count == 3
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
        self.client = self

    def start_session(self, *, snapshot: bool = False):
        self.snapshot_requests.append(snapshot)
        return nullcontext(f"session(snapshot={snapshot})")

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
                    project_place(envelope, self._lookup)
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
    assert summary.reconciliation.reconciled is True
    assert db.snapshot_requests == [True]
    assert place_collection.queries == [{}]
    assert store.run_windows == [(SourceKind.PLACE, window.partition_key, None)]
    assert aggregate_checksum(list(store.canonical_snapshots)) != ""


# ---------------------------------------------------------------------------
# 3. DEV candidate dual-registry readback compatibility (#1899 vs origin/dev)
# ---------------------------------------------------------------------------


def _verify_dev_candidate_readback(
    repo: InMemoryLearningHubRepository,
    registry: MlflowRegistryAdapter,
    model_name: str,
    version: str,
) -> dict[str, object]:
    """Mirror #1899 seed_dev_forecast_train_driver._print_state dual-store check."""
    durable = repo.get_model_version(model_name, version)
    match = registry._find_model_version(model_name, version)
    card = repo.get_model_card(model_name, version)
    if durable is None or match is None or card is None:
        raise ValueError(f"missing registration or card for {model_name}:{version}")

    validation = repo.get_validation_run(card.validation_run_id)
    if (
        validation is None
        or not validation.passed
        or (validation.model_name, validation.model_version, validation.dataset_snapshot_id)
        != (model_name, version, durable.dataset_snapshot_id)
    ):
        raise ValueError(f"missing or mismatched passed validation for {model_name}:{version}")

    raw = registry._require_client().get_model_version(model_name, str(match.version))
    remote = registry._to_domain(raw)
    registry.validate_production_model_version(durable)
    digest = registry._artifact_sha256(durable)

    lineage_fields = (
        "model_id",
        "artifact_uri",
        "dataset_snapshot_id",
        "feature_schema_version",
        "label_version",
        "metrics",
        "run_id",
        "git_sha",
    )
    same_lineage = all(getattr(durable, f) == getattr(remote, f) for f in lineage_fields)
    dev_only = (
        durable.stage == remote.stage == ModelStage.DEV
        and raw.status == "READY"
        and raw.current_stage == "None"
        and not raw.aliases
        and not durable.aliases
    )
    if not (
        same_lineage
        and dev_only
        and raw.source == durable.artifact_uri
        and raw.tags.get(registry._tag("artifact_sha256")) == digest
        and raw.run_id
        and raw.run_id == raw.tags.get(registry._tag("mlflow_run_id"))
        and card.is_complete
        and card.model_name == model_name
        and card.model_version == version
        and card.dataset_snapshot_id == durable.dataset_snapshot_id
    ):
        raise ValueError(f"candidate lineage or DEV stage differs for {model_name}:{version}")

    return {
        "model": model_name,
        "version": version,
        "mlflow_version": str(raw.version),
        "artifact_sha256": digest,
        "stage": durable.stage.value,
    }


@pytest.mark.parametrize("model_key", ["forecastops", "avm", "sitescore", "heatzone"])
def test_dev_candidate_mlflow_adapter_readback_matches_seed_state_contract(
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
    repo.save_model_version(candidate)
    repo.save_model_card(
        model_card(version, "snapshot-202612", "validation-run-1", model_name=model_name)
    )
    repo.save_validation_run(
        ValidationRun(
            validation_run_id="validation-run-1",
            model_name=model_name,
            model_version=version,
            dataset_snapshot_id="snapshot-202612",
            status=ValidationStatus.PASSED,
            metrics={"w4_smape": 0.11},
            baseline_metrics={"w4_smape": 0.15},
        )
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

    # Register through real SQLite MLflow client, then exercise production-bound readback.
    client = MlflowClient(tracking_uri=sqlite_uri, registry_uri=sqlite_uri)
    remote_bound = MlflowRegistryAdapter(
        repository=repo,
        tracking_uri="https://mlflow.invalid",
        client=client,
        experiment_name=f"compat-{model_key}",
    )
    remote_bound.register_model_version(candidate)

    receipt = _verify_dev_candidate_readback(repo, remote_bound, model_name, version)
    assert receipt["model"] == model_name
    assert receipt["version"] == version
    assert receipt["artifact_sha256"] == digest
    assert receipt["stage"] == "dev"


@pytest.mark.parametrize("model_key", ["sitescore", "heatzone"])
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "missing",
        "digest",
        "stage",
        "snapshot",
        "run",
        "alias",
        "pending",
        "missing-validation",
        "failed-validation",
        "foreign-validation",
    ],
)
def test_dev_candidate_readback_fails_closed_on_registry_or_validation_drift(
    model_key: str,
    failure: str | None,
) -> None:
    model_name = MODEL_SPECS[model_key].model_name
    version = "sim-202612"
    digest = "sha256:" + "b" * 64
    repo = InMemoryLearningHubRepository()
    candidate = replace(
        model_version(version, "snapshot", model_name=model_name),
        stage=ModelStage.DEV,
        aliases=frozenset(),
        monitoring_config={"artifact_sha256": digest},
    )
    repo.save_model_version(candidate)
    repo.save_model_card(model_card(version, "snapshot", "validation-run", model_name=model_name))
    if failure != "missing-validation":
        repo.save_validation_run(
            ValidationRun(
                validation_run_id="validation-run",
                model_name=model_name,
                model_version=version,
                dataset_snapshot_id=(
                    "another-snapshot" if failure == "foreign-validation" else "snapshot"
                ),
                status=(
                    ValidationStatus.FAILED
                    if failure == "failed-validation"
                    else ValidationStatus.PASSED
                ),
                metrics={},
                baseline_metrics={},
            )
        )

    client = Mock()
    registry = MlflowRegistryAdapter(
        repository=repo,
        tracking_uri="https://mlflow.invalid",
        client=client,
    )
    tags = registry._lineage_tags(candidate, mlflow_run_id="mlflow-server-run")
    raw = SimpleNamespace(
        name=model_name,
        version="17",
        current_stage="None",
        status="READY",
        aliases=[],
        source=candidate.artifact_uri,
        tags=tags,
        run_id="mlflow-server-run",
    )
    if failure == "digest":
        tags[registry._tag("artifact_sha256")] = "sha256:" + "e" * 64
    elif failure == "snapshot":
        tags[registry._tag("dataset_snapshot_id")] = "different"
    elif failure == "stage":
        raw.current_stage = "Production"
    elif failure == "run":
        raw.run_id = "different-run"
    search_result = copy(raw)
    if failure == "alias":
        raw.aliases = ["champion"]
    elif failure == "pending":
        raw.status = "PENDING_REGISTRATION"

    client.search_model_versions.return_value = [] if failure == "missing" else [search_result]
    client.get_model_version.return_value = raw

    if failure is None:
        receipt = _verify_dev_candidate_readback(repo, registry, model_name, version)
        assert receipt["stage"] == "dev"
    else:
        with pytest.raises(ValueError):
            _verify_dev_candidate_readback(repo, registry, model_name, version)
