from __future__ import annotations

import inspect
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from apps.data_platform.config import DataPlaneConfig
from apps.data_platform.contracts import (
    ORDERS_BUSINESS_TIMEZONE,
    BackfillWindow,
    ProjectionBatchResult,
    QuarantineReason,
    ReconciliationResult,
    SourceEnvelope,
    SourceKind,
)
from apps.data_platform.dlt_runtime import RawLoadResult
from apps.data_platform.identifiers import store_id_for_place, tenant_id_for_merchant
from apps.data_platform.mapping import SourceContractError, project_merchant
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.serialization import aggregate_checksum
from apps.data_platform.source import SNAPSHOT_SOURCE_KINDS, MongoSource, envelope_for_document
from apps.data_platform.tests.test_brand_classification_sync import (  # noqa: F401 -- reuse owned PG fixtures
    _merchant_doc,
    _pg_admin_params,
    live_store,
)
from product_ops.modeling.install_views import MODEL_READY_SQL_PATH


def _config() -> DataPlaneConfig:
    return DataPlaneConfig(
        mongo_uri="mongodb+srv://service:secret@approved.example/data",
        postgres_dsn="postgresql://service:secret@sql.example/oday",
        batch_size=100,
        max_records_per_run=1_000,
    )


def _window() -> BackfillWindow:
    return BackfillWindow(
        datetime(2026, 7, 23, tzinfo=UTC),
        datetime(2026, 7, 24, tzinfo=UTC),
        "2026-07-23",
    )


class FakeSource:
    def __init__(self, documents: Sequence[dict[str, Any]]) -> None:
        self.documents = documents
        self.requested_limits: list[int] = []

    def iter_envelopes(
        self,
        kind: SourceKind,
        window: BackfillWindow,
        *,
        run_id: str,
        resume_after: str | None,
        limit: int,
    ) -> Iterator[SourceEnvelope]:
        del window
        self.requested_limits.append(limit)
        selected = [
            document
            for document in self.documents
            if resume_after is None or str(document["_id"]) > resume_after
        ]
        for document in selected[:limit]:
            yield envelope_for_document(
                kind,
                document,
                run_id=run_id,
                observed_at=datetime(2026, 7, 24, tzinfo=UTC),
            )


class FakeRawLoader:
    def __init__(self, fail_on_call: int | None = None) -> None:
        self.calls = 0
        self.snapshots: set[str] = set()
        self.fail_on_call = fail_on_call

    def load(self, source_kind: SourceKind, envelopes: Sequence[SourceEnvelope]) -> RawLoadResult:
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise TimeoutError("retryable raw destination timeout")
        self.snapshots.update(value.source_snapshot_id for value in envelopes)
        return RawLoadResult(source_kind, len(envelopes), (f"load-{self.calls}",))


class FakeCanonicalStore:
    def __init__(self) -> None:
        self.checkpoints: dict[tuple[SourceKind, str], str] = {}
        self.run_valid: dict[str, set[str]] = {}
        self.run_quarantine: dict[str, dict[str, str]] = {}
        self.canonical_snapshots: set[str] = set()
        self.failed: list[tuple[str, tuple[str, ...]]] = []
        self.completed: list[tuple[str, dict[str, Any]]] = []
        self.run_windows: dict[str, BackfillWindow | None] = {}
        self.checkpoint_windows: list[BackfillWindow | None] = []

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
        del source_kind, partition_key, resumed_from, started_at
        self.run_windows[run_id] = window
        self.run_valid[run_id] = set()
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
                if source_kind is not SourceKind.MERCHANT:
                    raise AssertionError("FakeCanonicalStore supports merchant tests only")
                project_merchant(envelope)
            except SourceContractError as exc:
                reason = exc.reason_code.value
                reasons[reason] = reasons.get(reason, 0) + 1
                self.run_quarantine[envelope.run_id][envelope.source_snapshot_id] = reason
                continue
            checksum = f"{envelope.source_snapshot_id}:{envelope.content_sha256}"
            valid.append(checksum)
            self.run_valid[envelope.run_id].add(checksum)
            self.canonical_snapshots.add(envelope.source_snapshot_id)
        return ProjectionBatchResult(tuple(valid), reasons)

    def get_checkpoint(
        self,
        source_kind: SourceKind,
        partition_key: str,
        *,
        window: BackfillWindow | None = None,
    ) -> str | None:
        self.checkpoint_windows.append(window)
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
        assert valid_checksum == aggregate_checksum(list(valid))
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

    def complete_run(self, run_id: str, **kwargs: Any) -> None:
        self.completed.append((run_id, dict(kwargs)))

    def fail_run(
        self,
        run_id: str,
        *,
        source_kind: SourceKind,
        partition_key: str,
        source_snapshot_ids: Sequence[str],
        error: BaseException,
        retryable: bool,
    ) -> None:
        del source_kind, partition_key, error
        assert retryable is True
        self.failed.append((run_id, tuple(source_snapshot_ids)))


def _merchant(index: int, *, malformed: bool = False) -> dict[str, Any]:
    document: dict[str, Any] = {
        "_id": f"{index:04d}",
        "companyName": f"Merchant {index}",
        "country": "TW",
        "currency": "TWD",
        "operation": "active",
        "createdAt": "2026-07-23T01:00:00Z",
    }
    if malformed:
        document.pop("country")
        document.pop("createdAt")
    return document


def test_malformed_record_is_quarantined_without_stopping_valid_rows() -> None:
    store = FakeCanonicalStore()
    runner = DataPlaneRunner(
        _config(),
        source=FakeSource([_merchant(1), _merchant(2, malformed=True), _merchant(3)]),
        raw_loader=FakeRawLoader(),
        canonical_store=store,
    )
    summary = runner.run_partition(SourceKind.MERCHANT, _window())
    assert summary.status == "SUCCEEDED"
    assert summary.reconciliation.source_total == 3
    assert summary.reconciliation.valid_loaded == 2
    assert summary.reconciliation.quarantined_count == 1
    assert summary.reconciliation.quarantine_reason_counts == {
        QuarantineReason.MISSING_REQUIRED_FIELD.value: 1
    }


def test_content_addressed_projection_is_idempotent_across_runs() -> None:
    store = FakeCanonicalStore()
    source = FakeSource([_merchant(1), _merchant(2)])
    runner = DataPlaneRunner(
        _config(),
        source=source,
        raw_loader=FakeRawLoader(),
        canonical_store=store,
    )
    runner.run_partition(SourceKind.MERCHANT, _window(), resume=False)
    runner.run_partition(SourceKind.MERCHANT, _window(), resume=False)
    assert len(store.canonical_snapshots) == 2


def test_partition_is_complete_only_after_a_non_truncated_authoritative_read() -> None:
    store = FakeCanonicalStore()
    source = FakeSource([_merchant(1), _merchant(2), _merchant(3)])
    runner = DataPlaneRunner(
        _config(),
        source=source,
        raw_loader=FakeRawLoader(),
        canonical_store=store,
    )

    first = runner.run_partition(
        SourceKind.MERCHANT,
        _window(),
        resume=False,
        limit=2,
    )
    second = runner.run_partition(
        SourceKind.MERCHANT,
        _window(),
        resume=True,
        limit=2,
    )

    assert first.processed_count == 2
    assert source.requested_limits == [3, 3]
    assert store.completed[0][1]["partition_complete"] is False
    assert second.processed_count == 1
    assert store.completed[1][1]["partition_complete"] is True


def test_partition_at_exact_limit_is_proven_complete_by_one_row_probe() -> None:
    store = FakeCanonicalStore()
    source = FakeSource([_merchant(1), _merchant(2)])
    runner = DataPlaneRunner(
        _config(),
        source=source,
        raw_loader=FakeRawLoader(),
        canonical_store=store,
    )

    summary = runner.run_partition(
        SourceKind.MERCHANT,
        _window(),
        resume=False,
        limit=2,
    )

    assert summary.processed_count == 2
    assert source.requested_limits == [3]
    assert store.completed[0][1]["partition_complete"] is True


def test_retry_resumes_after_last_durable_checkpoint() -> None:
    documents = [_merchant(index) for index in range(101)]
    store = FakeCanonicalStore()
    raw_loader = FakeRawLoader(fail_on_call=2)
    runner = DataPlaneRunner(
        _config(),
        source=FakeSource(documents),
        raw_loader=raw_loader,
        canonical_store=store,
    )
    with pytest.raises(TimeoutError):
        runner.run_partition(SourceKind.MERCHANT, _window())
    assert store.checkpoints[(SourceKind.MERCHANT, "2026-07-23")] == "0099"
    assert len(store.failed) == 1
    assert len(store.failed[0][1]) == 1

    summary = runner.run_partition(SourceKind.MERCHANT, _window())
    assert summary.resumed_from == "0099"
    assert summary.processed_count == 1
    assert len(store.canonical_snapshots) == 101


@pytest.mark.parametrize("kind", list(SourceKind))
def test_runner_persists_only_bounds_applied_by_the_original_source(kind: SourceKind) -> None:
    # Exercise the real MongoSource query builder through the runner, not a
    # copied source-kind classifier or a fake which discards window arguments.
    database = MagicMock()
    collection = database.__getitem__.return_value
    cursor = collection.find.return_value.sort.return_value.limit.return_value.batch_size.return_value
    cursor.__iter__.return_value = iter(())
    config = _config()
    source = MongoSource(config, database=database)
    store = FakeCanonicalStore()
    window = BackfillWindow(
        datetime(2026, 7, 23, 4, tzinfo=UTC),
        datetime(2026, 7, 23, 8, tzinfo=UTC),
        "2026-07-23__2026-07-23",
    )
    runner = DataPlaneRunner(
        config, source=source, raw_loader=FakeRawLoader(), canonical_store=store
    )
    summary = runner.run_partition(kind, window)
    query = collection.find.call_args.args[0]
    if kind in {SourceKind.PLACE, SourceKind.DEVICE}:
        database.client.start_session.assert_called_once_with(snapshot=True)
        session_manager = database.client.start_session.return_value
        assert collection.find.call_args.kwargs["session"] is session_manager.__enter__.return_value
        session_manager.__exit__.assert_called_once()
    else:
        database.client.start_session.assert_not_called()
        assert collection.find.call_args.kwargs.get("session") is None
    cursor.close.assert_called_once()
    if kind in SNAPSHOT_SOURCE_KINDS:
        assert query == {}
        assert store.run_windows[summary.run_id] is None
        assert store.checkpoint_windows == [None]
    else:
        assert query["$or"]
        for predicate in query["$or"]:
            assert list(predicate.values()) == [{"$gte": window.start, "$lt": window.end}]
        assert store.run_windows[summary.run_id] is window
        assert store.checkpoint_windows == [window]
    assert summary.processed_count == 0
    assert store.completed[0][1]["partition_complete"] is True


@pytest.mark.parametrize("fail_loading", [False, True])
def test_reference_source_closes_snapshot_after_sentinel_or_failed_batch(fail_loading: bool) -> None:
    database = MagicMock()
    collection = database.__getitem__.return_value
    cursor = collection.find.return_value.sort.return_value.limit.return_value.batch_size.return_value
    cursor.__iter__.return_value = iter(({"_id": "place-1"}, {"_id": "place-2"}))
    events: list[str] = []
    cursor.close.side_effect = lambda: events.append("cursor")
    session_manager = database.client.start_session.return_value
    session_manager.__exit__.side_effect = lambda *_: events.append("session")
    config = _config()
    store = FakeCanonicalStore()

    def account_for_batch(kind, envelopes, *, partition_key):
        assert kind is SourceKind.PLACE and partition_key == _window().partition_key
        for envelope in envelopes:
            store.run_quarantine[envelope.run_id][envelope.source_snapshot_id] = "fixture"
        return ProjectionBatchResult((), {"fixture": len(envelopes)})

    store.apply_batch = account_for_batch
    raw = FakeRawLoader(fail_on_call=1 if fail_loading else None)
    runner = DataPlaneRunner(
        config, source=MongoSource(config, database=database), raw_loader=raw, canonical_store=store,
    )

    if fail_loading:
        with pytest.raises(TimeoutError, match="retryable raw destination timeout"):
            runner.run_partition(SourceKind.PLACE, _window(), resume=False, limit=1)
        assert not store.completed
    else:
        runner.run_partition(SourceKind.PLACE, _window(), resume=False, limit=1)
        assert store.completed[0][1]["partition_complete"] is False
    assert events == ["cursor", "session"]


@pytest.mark.requires_live_env
@pytest.mark.parametrize("live_store", ["canonical"], indirect=True)
def test_postgresql_unchanged_reference_snapshots_still_reconcile(live_store) -> None:  # noqa: F811
    from psycopg import sql

    with live_store.connect() as connection:
        connection.execute("CREATE SCHEMA fongniao_raw")

    references = {
        SourceKind.MERCHANT: _merchant_doc("merchant-1"),
        SourceKind.PLACE: {
            "_id": "place-1", "title": "Source Place", "operation": "active",
            "publish": True, "type": "laundry", "createdAt": "2022-01-02T00:00:00Z",
            "merchant": {"_id": "merchant-1"},
            "geolocation": {"coordinates": [121.5, 25.04]},
        },
        SourceKind.DEVICE: {
            "_id": "device-1", "hwid": "HW-1", "enable": True,
            "model": "WASH-1", "createdAt": "2022-01-03T00:00:00Z",
            "merchant": {"_id": "merchant-1"}, "place": {"_id": "place-1"},
            "product": {"_id": "product-1"},
        },
    }
    with live_store.connect() as connection:
        for kind in references:
            connection.execute(sql.SQL(
                "CREATE TABLE {} (source_snapshot_id TEXT PRIMARY KEY, "
                "content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL)"
            ).format(sql.Identifier("fongniao_raw", f"raw_{kind.value}")))

    def land_raw(kind, envelopes):
        with live_store.connect() as connection:
            statement = sql.SQL(
                "INSERT INTO {} VALUES (%s, %s, %s) "
                "ON CONFLICT (source_snapshot_id) DO UPDATE SET "
                "run_id = EXCLUDED.run_id, content_sha256 = EXCLUDED.content_sha256"
            ).format(sql.Identifier("fongniao_raw", f"raw_{kind.value}"))
            for envelope in envelopes:
                connection.execute(statement, (
                    envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id,
                ))
        return RawLoadResult(kind, len(envelopes), ())

    config = _config()
    raw = MagicMock(spec=FakeRawLoader)
    raw.load.side_effect = land_raw
    window = _window()
    following = BackfillWindow(
        window.end, window.end + timedelta(days=1), window.end.date().isoformat(),
    )
    runners = {
        kind: DataPlaneRunner(config, source=FakeSource([document]), raw_loader=raw, canonical_store=live_store.store)
        for kind, document in references.items()
    }
    original = {kind: runner.run_partition(kind, window) for kind, runner in runners.items()}
    repeats = {kind: runner.run_partition(kind, following) for kind, runner in runners.items()}
    for kind, repeated in repeats.items():
        assert repeated.reconciliation.canonical_count == 1
        assert repeated.reconciliation.reconciled
        with live_store.connect() as connection:
            [(first_run, snapshot_id)] = connection.execute(
                "SELECT DISTINCT run_id::text, source_snapshot_id FROM data_plane.canonical_lineage "
                "WHERE source_kind = %s",
                (kind.value,),
            ).fetchall()
            assert first_run == original[kind].run_id
            for run in (original[kind], repeated):
                membership = ([snapshot_id], run.finished_at) if kind != SourceKind.MERCHANT else (None, None)
                assert connection.execute(
                    "SELECT partition_complete, reconciled, reference_snapshot_ids, "
                    "reference_snapshot_finished_at FROM data_plane.ingestion_runs WHERE run_id = %s",
                    (run.run_id,),
                ).fetchone() == (True, True, *membership)

    with live_store.connect() as connection:
        connection.execute("UPDATE fongniao_raw.raw_device SET content_sha256 = %s", ("f" * 64,))
    device_run = repeats[SourceKind.DEVICE]
    tampered = live_store.store.reconcile(
        device_run.run_id, SourceKind.DEVICE, device_run.processed_count,
        device_run.reconciliation.source_checksum, device_run.reconciliation.valid_checksum,
    )
    assert tampered.canonical_count == 0
    assert not tampered.reconciled

    with live_store.connect() as connection:
        connection.execute("UPDATE core.stores SET source_store_id = 'unmapped-place'")
    rejected = runners[SourceKind.DEVICE].run_partition(SourceKind.DEVICE, following, resume=False)
    assert rejected.reconciliation.reconciled
    assert rejected.reconciliation.canonical_count == 0
    assert rejected.reconciliation.quarantine_reason_counts == {"MISSING_PLACE_MAPPING": 1}
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT reference_snapshot_ids, reference_snapshot_finished_at FROM data_plane.ingestion_runs "
            "WHERE run_id = %s",
            (rejected.run_id,),
        ).fetchone() == (None, None)

    with pytest.raises(ValueError, match="sealed reference snapshot"):
        runners[SourceKind.DEVICE].run_partition(
            SourceKind.DEVICE, following, resume=False, run_id=device_run.run_id,
        )
    live_store.store.fail_run(
        device_run.run_id, source_kind=SourceKind.DEVICE, partition_key=following.partition_key,
        source_snapshot_ids=(), error=RuntimeError("late writer"), retryable=False,
    )
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT status, reference_snapshot_finished_at FROM data_plane.ingestion_runs WHERE run_id = %s",
            (device_run.run_id,),
        ).fetchone() == ("SUCCEEDED", device_run.finished_at)

        connection.execute("UPDATE core.stores SET source_store_id = 'place-1'")
    device = references[SourceKind.DEVICE]
    second_device = {**device, "_id": "device-2", "hwid": "HW-2"}
    paged = DataPlaneRunner(
        config,
        source=FakeSource([device, second_device]),
        raw_loader=raw,
        canonical_store=live_store.store,
    )
    first_page = paged.run_partition(SourceKind.DEVICE, following, resume=False, limit=1)
    last_page = paged.run_partition(SourceKind.DEVICE, following, limit=1)
    assert last_page.resumed_from == "device-1"
    with live_store.connect() as connection:
        for run, at_eof in ((first_page, False), (last_page, True)):
            assert connection.execute(
                "SELECT partition_complete, reference_snapshot_ids FROM data_plane.ingestion_runs WHERE run_id = %s",
                (run.run_id,),
            ).fetchone() == (at_eof, None)

        # A pre-upgrade lineage row can learn its parent from the same content,
        # without changing the first projection clock or inventing old coverage.
        legacy_run, legacy_clock = connection.execute(
            "UPDATE data_plane.canonical_lineage SET reference_store_id = NULL "
            "WHERE source_kind = 'device' AND source_id = 'device-2' "
            "RETURNING run_id::text, projected_at",
        ).fetchone()
    full = paged.run_partition(SourceKind.DEVICE, following, resume=False)
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT run_id::text, projected_at, reference_store_id FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'device' AND source_id = 'device-2'",
        ).fetchone() == (legacy_run, legacy_clock, store_id_for_place("place-1"))
        old_ids = connection.execute(
            "SELECT reference_snapshot_ids FROM data_plane.ingestion_runs WHERE run_id = %s",
            (full.run_id,),
        ).fetchone()[0]
        assert len(old_ids) == 2

    place = references[SourceKind.PLACE]
    places = DataPlaneRunner(
        config, source=FakeSource([place, {**place, "_id": "place-2", "title": "Other Place"}]),
        raw_loader=raw, canonical_store=live_store.store,
    )
    reference_day = datetime.now(ORDERS_BUSINESS_TIMEZONE).date() - timedelta(days=1)
    reference_window = BackfillWindow(following.start, following.end, reference_day.isoformat())
    place_run = places.run_partition(SourceKind.PLACE, reference_window, resume=False)
    moved = DataPlaneRunner(
        config,
        source=FakeSource([{**device, "place": {"_id": "place-2"}}, second_device]),
        raw_loader=raw,
        canonical_store=live_store.store,
    ).run_partition(SourceKind.DEVICE, reference_window, resume=False)
    with live_store.connect() as connection:
        new_ids = connection.execute(
            "SELECT reference_snapshot_ids FROM data_plane.ingestion_runs WHERE run_id = %s",
            (moved.run_id,),
        ).fetchone()[0]
        assert len(new_ids) == 2 and len(set(old_ids).intersection(new_ids)) == 1
        assert connection.execute(
            "SELECT reference_snapshot_ids FROM data_plane.ingestion_runs WHERE run_id = %s",
            (full.run_id,),
        ).fetchone() == (old_ids,)
        assert set(connection.execute(
            "SELECT source_snapshot_id, reference_store_id FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'device' AND source_id = 'device-1'",
        ).fetchall()) == {
            (next(iter(set(old_ids).difference(new_ids))), store_id_for_place("place-1")),
            (next(iter(set(new_ids).difference(old_ids))), store_id_for_place("place-2")),
        }
        connection.execute(MODEL_READY_SQL_PATH.read_text(encoding="utf-8"))
        tenant = tenant_id_for_merchant("merchant-1")
        cutoff = moved.finished_at + timedelta(microseconds=1)
        rows = connection.execute(
            "SELECT store_id, place_run_id::text, device_run_id::text, reference_ready_at "
            "FROM model_ready.forecast_reference_days WHERE tenant_id = %s AND business_date = %s "
            "AND reference_ready_at < %s AND %s < reference_effective_until",
            (tenant, reference_day, cutoff, cutoff),
        ).fetchall()
        assert set(rows) == {
            (store_id_for_place(store), place_run.run_id, moved.run_id, moved.finished_at)
            for store in ("place-1", "place-2")
        }


@pytest.mark.requires_live_env
def test_postgresql_run_and_checkpoint_preserve_actual_window_identity(live_store) -> None:  # noqa: F811 -- imported pytest fixture
    store = live_store.store
    window = BackfillWindow(
        datetime(2026, 7, 23, 4, tzinfo=UTC),
        datetime(2026, 7, 23, 8, tzinfo=UTC),
        "2026-07-23__2026-07-23",
    )
    alias = BackfillWindow(
        datetime(2026, 7, 23, 10, tzinfo=UTC),
        datetime(2026, 7, 23, 12, tzinfo=UTC),
        window.partition_key,
    )
    run_id = str(uuid4())
    store.begin_run(run_id, SourceKind.ORDERS, window.partition_key, None, window.end, window=window)
    envelope = envelope_for_document(
        SourceKind.ORDERS,
        {"_id": "000000000000000000000001", "createdAt": window.start.isoformat()},
        run_id=run_id,
        observed_at=window.end,
    )
    store.record_checkpoint(SourceKind.ORDERS, window.partition_key, envelope, 1)

    # Reopen a store as a worker restart would. The existing checkpoint FK,
    # not a label-only lookup or a second cursor registry, owns provenance.
    restarted = live_store.build()
    assert restarted.get_checkpoint(SourceKind.ORDERS, window.partition_key, window=window) == envelope.source_id
    assert restarted.get_checkpoint(SourceKind.ORDERS, alias.partition_key, window=alias) is None
    assert restarted.get_checkpoint(SourceKind.ORDERS, window.partition_key) is None
    assert restarted.get_checkpoint(SourceKind.TRADE, window.partition_key, window=window) is None
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT window_start, window_end FROM data_plane.ingestion_runs WHERE run_id = %s",
            (run_id,),
        ).fetchone() == (window.start, window.end)

    # Original runner -> MongoSource -> PostgreSQL complete_run, including a
    # zero-new-row EOF. Aliased labels must use the initial-read query, not A's
    # cursor; zero-row completion does not transfer A's checkpoint to B.
    collection = MagicMock()
    query_cursor = collection.find.return_value.sort.return_value.limit.return_value.batch_size.return_value
    query_cursor.__iter__.return_value = iter(())
    runner = DataPlaneRunner(
        _config(), source=MongoSource(_config(), database={"orders": collection}),
        raw_loader=FakeRawLoader(), canonical_store=restarted,
    )
    for bounds, expected_cursor in ((window, envelope.source_id), (alias, None)):
        summary = runner.run_partition(SourceKind.ORDERS, bounds)
        assert summary.resumed_from == expected_cursor
        assert summary.processed_count == 0
        assert summary.final_cursor == expected_cursor
        query = collection.find.call_args.args[0]
        if expected_cursor is None:
            assert "$and" not in query
            predicates = query["$or"]
        else:
            assert str(query["$and"][1]["_id"]["$gt"]) == expected_cursor
            predicates = query["$and"][0]["$or"]
        for predicate in predicates:
            assert list(predicate.values()) == [{"$gte": bounds.start, "$lt": bounds.end}]
        with live_store.connect() as connection:
            assert connection.execute(
                "SELECT window_start, window_end, resumed_from, final_cursor, "
                "partition_complete, reconciled FROM data_plane.ingestion_runs WHERE run_id = %s",
                (summary.run_id,),
            ).fetchone() == (bounds.start, bounds.end, expected_cursor, expected_cursor, True, True)
    assert restarted.get_checkpoint(SourceKind.ORDERS, window.partition_key, window=window) == envelope.source_id

    # Exact replay remains compatible, but a reused UUID cannot adopt or erase
    # window/source/partition/cursor identity, even before any source is read.
    restarted.begin_run(run_id, SourceKind.ORDERS, window.partition_key, None, window.end, window=window)
    for kind, key, bounds, cursor in (
        (SourceKind.ORDERS, window.partition_key, alias, None),
        (SourceKind.ORDERS, window.partition_key, None, None),
        (SourceKind.TRANSACTION, window.partition_key, window, None),
        (SourceKind.ORDERS, "another-label", None, None),
        (SourceKind.ORDERS, window.partition_key, window, "advanced-cursor"),
    ):
        with pytest.raises(ValueError, match="different extraction identity"):
            restarted.begin_run(run_id, kind, key, cursor, window.end, window=bounds)

    # Existing metadata callers keep their original signature and NULL bounds;
    # new extraction calls must not silently reclassify their unproven history.
    metadata_id = str(uuid4())
    restarted.begin_run(metadata_id, SourceKind.PLACE, window.partition_key, None, window.end)
    with pytest.raises(ValueError, match="different extraction identity"):
        restarted.begin_run(metadata_id, SourceKind.PLACE, window.partition_key, None, window.end, window=window)
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT window_start, window_end FROM data_plane.ingestion_runs WHERE run_id = %s",
            (metadata_id,),
        ).fetchone() == (None, None)
        # A checkpoint accidentally linked to another source kind/label is not
        # evidence for the requested extraction, despite a matching cursor.
        connection.execute(
            "UPDATE data_plane.checkpoints SET run_id = %s WHERE source_kind = 'orders'",
            (metadata_id,),
        )
    assert restarted.get_checkpoint(SourceKind.ORDERS, window.partition_key, window=window) is None


@pytest.mark.requires_live_env
def test_postgresql_window_install_is_additive_and_leaves_legacy_scope_unproven(live_store) -> None:  # noqa: F811 -- imported pytest fixture
    from psycopg.errors import CheckViolation

    store = live_store.store
    legacy_id = str(uuid4())
    with live_store.connect() as connection:
        connection.execute(
            "ALTER TABLE data_plane.ingestion_runs "
            "DROP CONSTRAINT ingestion_runs_window_bounds_check, "
            "DROP COLUMN window_start, DROP COLUMN window_end"
        )
        connection.execute(
            "INSERT INTO data_plane.ingestion_runs "
            "(run_id, source_database, source_kind, partition_key, status, started_at) "
            "VALUES (%s, 'fongniao_prod', 'orders', '2026-07-23', 'FAILED', %s)",
            (legacy_id, _window().start),
        )
    store.install()
    store.install()
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT window_start, window_end FROM data_plane.ingestion_runs WHERE run_id = %s",
            (legacy_id,),
        ).fetchone() == (None, None)
        for start, end in (
            (_window().start, None), (None, _window().end),
            (_window().start, _window().start), (_window().end, _window().start),
        ):
            with pytest.raises(CheckViolation), connection.transaction():
                connection.execute(
                    "UPDATE data_plane.ingestion_runs SET window_start = %s, window_end = %s "
                    "WHERE run_id = %s", (start, end, legacy_id),
                )
    legacy_envelope = envelope_for_document(
        SourceKind.ORDERS, {"_id": "legacy-cursor"}, run_id=legacy_id, observed_at=_window().end
    )
    store.record_checkpoint(SourceKind.ORDERS, _window().partition_key, legacy_envelope, 1)
    assert store.get_checkpoint(SourceKind.ORDERS, _window().partition_key, window=_window()) is None


def test_production_constructor_has_no_fixture_or_synthetic_fallback() -> None:
    source = inspect.getsource(DataPlaneRunner.from_env)
    assert "MongoSource(config)" in source
    assert "DltRawLoader(config)" in source
    assert "PsycopgCanonicalStore(config)" in source
    assert "fixture" not in source.lower()
    assert "synthetic" not in source.lower()


class _WindowedCollection:
    """A Mongo collection double that evaluates the original window query.

    It applies the exact ``$or``/``$and``/``$gte``/``$lt``/``$gt`` predicates
    MongoSource emits, so an order whose createdAt and updatedAt fall in
    adjacent windows is selected by both, as it is by the real source.
    """

    def __init__(self, documents: Sequence[dict[str, Any]]) -> None:
        self.documents = list(documents)
        self.queries: list[dict[str, Any]] = []

    @classmethod
    def _matches(cls, document: dict[str, Any], query: dict[str, Any]) -> bool:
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
                for operator, bound in condition.items():
                    bound = str(bound) if key == "_id" else bound
                    if not {
                        "$gte": lambda v, b: v >= b,
                        "$lt": lambda v, b: v < b,
                        "$gt": lambda v, b: v > b,
                    }[operator](value, bound):
                        return False
        return True

    def find(self, query: dict[str, Any], projection: Any = None, **_: Any) -> _WindowedCursor:
        del projection
        self.queries.append(query)
        return _WindowedCursor(
            sorted((d for d in self.documents if self._matches(d, query)), key=lambda d: str(d["_id"]))
        )


class _WindowedCursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self._documents = documents

    def sort(self, *_: Any) -> _WindowedCursor:
        return self

    def limit(self, count: int) -> _WindowedCursor:
        self._documents = self._documents[:count]
        return self

    def batch_size(self, _: int) -> _WindowedCursor:
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter([dict(document) for document in self._documents])

    def close(self) -> None:
        return None


def _orders_plane(live_store, places: Sequence[str]):  # noqa: F811 -- imported pytest fixture
    """Load the merchant/place references and land raw rows like the original loader."""
    from psycopg import sql

    with live_store.connect() as connection:
        connection.execute("CREATE SCHEMA fongniao_raw")
        for kind in (SourceKind.MERCHANT, SourceKind.PLACE, SourceKind.ORDERS):
            connection.execute(sql.SQL(
                "CREATE TABLE {} (source_snapshot_id TEXT PRIMARY KEY, "
                "content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL)"
            ).format(sql.Identifier("fongniao_raw", f"raw_{kind.value}")))

    def land_raw(kind, envelopes):
        with live_store.connect() as connection:
            statement = sql.SQL(
                "INSERT INTO {} VALUES (%s, %s, %s) "
                "ON CONFLICT (source_snapshot_id) DO UPDATE SET "
                "run_id = EXCLUDED.run_id, content_sha256 = EXCLUDED.content_sha256"
            ).format(sql.Identifier("fongniao_raw", f"raw_{kind.value}"))
            for envelope in envelopes:
                connection.execute(statement, (
                    envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id,
                ))
        return RawLoadResult(kind, len(envelopes), ())

    raw = MagicMock(spec=FakeRawLoader)
    raw.load.side_effect = land_raw
    config = _config()
    references = {
        SourceKind.MERCHANT: [_merchant_doc("merchant-1"), _merchant_doc("merchant-2", name="Other")],
        SourceKind.PLACE: [
            {
                "_id": place, "title": f"Source {place}", "operation": "active",
                "publish": True, "type": "laundry", "createdAt": "2022-01-02T00:00:00Z",
                "merchant": {"_id": "merchant-1"},
                "geolocation": {"coordinates": [121.5, 25.04]},
            }
            for place in places
        ],
    }
    for kind, documents in references.items():
        summary = DataPlaneRunner(
            config, source=FakeSource(documents), raw_loader=raw, canonical_store=live_store.store,
        ).run_partition(kind, _window())
        assert summary.reconciliation.reconciled, summary.reconciliation
    return config, raw


def _order(order_id: str, place: str, created: datetime, updated: datetime, amount: int = 50) -> dict[str, Any]:
    return {
        "_id": order_id, "state": "TRADE_SUCCESS", "merchant": "merchant-1", "place": place,
        "amount": amount, "currency": "TWD", "payment": {"payGateway": "card"},
        "createdAt": created, "updatedAt": updated,
    }


def _taipei(day: Any, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ORDERS_BUSINESS_TIMEZONE).astimezone(UTC)


@pytest.mark.requires_live_env
@pytest.mark.parametrize("live_store", ["canonical"], indirect=True)
def test_postgresql_order_selected_by_adjacent_windows_reconciles_on_first_lineage(live_store) -> None:  # noqa: F811
    """SIMULATED single order: created 23:59 Taipei on D, updated 00:01 on D+1.

    Both original window predicates select it. The second run projects the
    identical content-addressed snapshot, whose immutable lineage belongs to
    the first run; it must reconcile against that record, not fail as
    raw=1 canonical=0 (receipt d4031ec-original-orders-cross-day-...).
    """
    from datetime import date

    config, raw = _orders_plane(live_store, ["place-1"])
    first_day, next_day = date(2026, 5, 24), date(2026, 5, 25)
    document = _order(
        "order-cross-day", "place-1", _taipei(first_day, 23, 59), _taipei(next_day, 0, 1),
    )
    collection = _WindowedCollection([document])
    runner = DataPlaneRunner(
        config, source=MongoSource(config, database={"orders": collection}),
        raw_loader=raw, canonical_store=live_store.store,
    )
    windows = [BackfillWindow.for_orders_business_day(day) for day in (first_day, next_day)]
    first = runner.run_partition(SourceKind.ORDERS, windows[0])
    with live_store.connect() as connection:
        [owner] = connection.execute(
            "SELECT run_id::text, projected_at, tenant_id FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'orders'"
        ).fetchall()
    second = runner.run_partition(SourceKind.ORDERS, windows[1])

    for summary in (first, second):
        assert summary.processed_count == 1
        assert summary.status == "SUCCEEDED"
        assert summary.reconciliation.reconciled, summary.reconciliation
        assert summary.reconciliation.raw_count == summary.reconciliation.canonical_count == 1
        assert summary.reconciliation.quarantined_count == 0
    assert second.reconciliation.canonical_checksum == first.reconciliation.canonical_checksum
    with live_store.connect() as connection:
        # The first run stays the immutable lineage owner; nothing is rewritten.
        assert connection.execute(
            "SELECT run_id::text, projected_at, tenant_id FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'orders'"
        ).fetchall() == [owner]
        assert owner[0] == first.run_id
        assert connection.execute("SELECT count(*) FROM core.transactions").fetchone() == (1,)
        assert connection.execute(
            "SELECT run_id, status, partition_complete, reconciled FROM data_plane.ingestion_runs "
            "WHERE source_kind = 'orders' ORDER BY window_start"
        ).fetchall() == [
            (UUID(first.run_id), "SUCCEEDED", True, True),
            (UUID(second.run_id), "SUCCEEDED", True, True),
        ]

    # Fail closed: a raw row whose content no longer matches any canonical
    # record is still unreconciled, even with a prior lineage for its snapshot.
    with live_store.connect() as connection:
        connection.execute("UPDATE fongniao_raw.raw_orders SET content_sha256 = %s", ("f" * 64,))
    tampered = live_store.store.reconcile(
        second.run_id, SourceKind.ORDERS, second.processed_count,
        second.reconciliation.source_checksum, second.reconciliation.valid_checksum,
    )
    assert tampered.canonical_count == 0
    assert not tampered.reconciled

    # Fail closed on tenant scope: the same snapshot recorded for another
    # tenant is not "the identical record for this tenant".
    other_tenant = tenant_id_for_merchant("merchant-2")
    with live_store.connect() as connection:
        connection.execute(
            "UPDATE data_plane.canonical_lineage SET tenant_id = %s WHERE source_kind = 'orders'",
            (other_tenant,),
        )
    with pytest.raises(ValueError, match="conflicts with its recorded canonical lineage"):
        runner.run_partition(SourceKind.ORDERS, windows[1], resume=False)
    with live_store.connect() as connection:
        assert connection.execute(
            "SELECT run_id::text, projected_at, tenant_id FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'orders'"
        ).fetchall() == [(owner[0], owner[1], other_tenant)]


@pytest.mark.requires_live_env
@pytest.mark.parametrize("live_store", ["canonical"], indirect=True)
def test_postgresql_multi_day_taipei_backfill_passes_day_five(live_store) -> None:  # noqa: F811
    """SIMULATED six Taipei business days, two stores, a boundary order every night.

    Receipt forecast-798f30bf-native-196-day-... stopped on day five with
    raw=25 canonical=24. Every day must now reconcile, every order lands once,
    and each boundary order keeps its earlier day's run as lineage owner.
    """
    from datetime import date

    places = ["place-1", "place-2"]
    config, raw = _orders_plane(live_store, places)
    days = [date(2026, 5, 21) + timedelta(days=offset) for offset in range(6)]
    documents: list[dict[str, Any]] = []
    boundary: dict[str, date] = {}
    for day in days:
        for place in places:
            for index, hour in enumerate((1, 9, 15)):
                at = _taipei(day, hour)
                documents.append(_order(f"{place}-ORD-{day:%Y%m%d}-{index}", place, at, at, amount=10 + index))
            created, updated = _taipei(day, 23, 59), _taipei(day + timedelta(days=1), 0, 1)
            order_id = f"{place}-ORD-{day:%Y%m%d}-cross"
            documents.append(_order(order_id, place, created, updated, amount=7))
            boundary[order_id] = day
    runner = DataPlaneRunner(
        config, source=MongoSource(config, database={"orders": _WindowedCollection(documents)}),
        raw_loader=raw, canonical_store=live_store.store,
    )
    summaries = [
        runner.run_partition(SourceKind.ORDERS, BackfillWindow.for_orders_business_day(day)) for day in days
    ]
    for index, summary in enumerate(summaries):
        # Day one has no prior night; every later day re-reads one boundary order per store.
        expected = 8 + (2 if index else 0)
        assert summary.partition_key == f"{days[index]}@Asia/Taipei"
        assert summary.processed_count == expected
        assert summary.status == "SUCCEEDED", (index + 1, summary.reconciliation)
        assert summary.reconciliation.canonical_count == expected
    assert summaries[4].reconciliation.reconciled
    with live_store.connect() as connection:
        assert connection.execute("SELECT count(*) FROM core.transactions").fetchone() == (len(documents),)
        owners = dict(connection.execute(
            "SELECT source_id, run_id::text FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'orders' AND source_id LIKE '%%-cross'"
        ).fetchall())
        assert owners == {order_id: summaries[days.index(day)].run_id for order_id, day in boundary.items()}
        assert connection.execute(
            "SELECT count(*) FROM data_plane.canonical_lineage WHERE source_kind = 'orders'"
        ).fetchone() == (len(documents),)
        assert {tenant for (tenant,) in connection.execute(
            "SELECT DISTINCT tenant_id FROM data_plane.canonical_lineage WHERE source_kind = 'orders'"
        ).fetchall()} == {tenant_id_for_merchant("merchant-1")}
