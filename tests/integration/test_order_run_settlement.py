"""Settle stranded orders runs through the real backfill CLI, store and views.

SIMULATED data only. An isolated PostgreSQL holds the real control schema and
the installed model-ready views; a small in-memory collection stands in for the
source and a merge-by-snapshot loader for dlt. The stranded runs reproduce the
four shapes found in dev on 2026-12-20: reconciliation failures with and
without records of their own, and runs left RUNNING, plus a failure that had
already projected records.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from apps.data_platform.config import DataPlaneConfig
from apps.data_platform.contracts import BackfillWindow, SourceKind
from apps.data_platform.dlt_runtime import RawLoadResult
from apps.data_platform.identifiers import (
    brand_id_for_merchant,
    store_id_for_place,
    tenant_id_for_merchant,
)
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.source import MongoSource
from apps.data_platform.store import PsycopgCanonicalStore
from product_ops.data_platform import backfill
from product_ops.modeling.install_views import ModelReadyViewInstaller

FIRST_DAY = date(2026, 1, 1)
DAYS = 35
MERCHANT, PLACE = "SIMULATED-merchant", "SIMULATED-place"
EVIDENCE_DIR = (
    Path(__file__).resolve().parents[2]
    / "docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223"
)

CORE_SCHEMA = """
CREATE SCHEMA core;
CREATE SCHEMA fongniao_raw;
CREATE TABLE core.tenants (tenant_id UUID PRIMARY KEY);
CREATE TABLE core.brands (
    brand_id UUID PRIMARY KEY, tenant_id UUID NOT NULL, brand_code TEXT NOT NULL
);
CREATE TABLE core.stores (
    store_id UUID PRIMARY KEY, tenant_id UUID NOT NULL, brand_id UUID NOT NULL,
    source_store_id TEXT, store_format_code TEXT, opened_on DATE, address_id UUID,
    effective_from TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01Z',
    effective_to TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31Z',
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01Z'
);
CREATE TABLE core.machines (
    machine_id UUID PRIMARY KEY, store_id UUID NOT NULL, source_machine_id TEXT,
    machine_status TEXT NOT NULL DEFAULT 'active',
    effective_from TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01Z',
    effective_to TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31Z',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT '2024-01-01Z'
);
CREATE TABLE core.machine_status_events (status_event_id UUID PRIMARY KEY);
CREATE TABLE core.transactions (
    transaction_id UUID PRIMARY KEY, source_transaction_id TEXT, store_id UUID NOT NULL,
    machine_id UUID, member_id UUID, event_time TIMESTAMPTZ, observation_time TIMESTAMPTZ,
    payment_time TIMESTAMPTZ, gross_amount NUMERIC, discount_amount NUMERIC, net_amount NUMERIC,
    currency TEXT, payment_method TEXT, transaction_status TEXT, refund_of_transaction_id UUID,
    price_schedule_id UUID, promotion_id UUID, source_system TEXT, ingested_at TIMESTAMPTZ
);
CREATE TABLE fongniao_raw.raw_orders (
    source_snapshot_id TEXT PRIMARY KEY, content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL
);
"""


class _Client:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return self.connection.execute(sql.replace("?", "%s"), params) if params else (
            self.connection.execute(sql)
        )

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.execute(sql, params)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        return next(iter(self.query(sql, params)), None)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self.connection.transaction():
            yield


class _Orders:
    """The slice of a Mongo collection that MongoSource uses."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}
        self._rows: list[dict[str, Any]] = []

    def find(self, query: dict[str, Any], *_args: Any, **_kwargs: Any) -> _Orders:
        def in_window(document: dict[str, Any]) -> bool:
            return any(
                bounds["$gte"] <= document[name] < bounds["$lt"]
                for clause in query["$or"]
                for name, bounds in clause.items()
            )

        self._rows = [dict(value) for value in self.documents.values() if in_window(value)]
        return self

    def sort(self, key: str, _direction: int) -> _Orders:
        self._rows.sort(key=lambda value: value[key])
        return self

    def limit(self, count: int) -> _Orders:
        self._rows = self._rows[:count]
        return self

    def batch_size(self, _size: int) -> _Orders:
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)

    def close(self) -> None:
        return None


class _RawLoader:
    """dlt's merge on source_snapshot_id: a later run takes over the raw row."""

    def __init__(self, connect: Any) -> None:
        self._connect = connect

    def load(self, source_kind: SourceKind, envelopes: Any) -> RawLoadResult:
        with self._connect() as connection:
            for envelope in envelopes:
                connection.execute(
                    "INSERT INTO fongniao_raw.raw_orders VALUES (%s, %s, %s) "
                    "ON CONFLICT (source_snapshot_id) DO UPDATE SET run_id = EXCLUDED.run_id",
                    (envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id),
                )
        return RawLoadResult(source_kind, len(envelopes), ())


def _at(offset: int, hour: int = 0) -> datetime:
    return datetime.combine(FIRST_DAY, datetime.min.time(), UTC) + timedelta(days=offset, hours=hour)


def _window(first: int, end: int) -> BackfillWindow:
    start, stop = _at(first), _at(end)
    return BackfillWindow(start, stop, f"{start.date()}__{stop.date()}")


class Plane:
    """One simulated store with one order a day, driven by the production code."""

    def __init__(self, database: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.connect = database.connect
        self.orders = _Orders()
        self.config = DataPlaneConfig(
            mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
            postgres_dsn="postgresql://simulated@sql.example/oday",
        )
        self.store = PsycopgCanonicalStore(self.config, connection_factory=self.connect)
        with self.connect() as connection:
            connection.execute(CORE_SCHEMA)
            self.store.install()
            tenant, brand = tenant_id_for_merchant(MERCHANT), brand_id_for_merchant(MERCHANT)
            connection.execute("INSERT INTO core.tenants VALUES (%s)", (tenant,))
            connection.execute(
                "INSERT INTO core.brands VALUES (%s, %s, %s)", (brand, tenant, f"fongniao_{MERCHANT}")
            )
            connection.execute(
                "INSERT INTO core.stores (store_id, tenant_id, brand_id, source_store_id) "
                "VALUES (%s, %s, %s, %s)", (store_id_for_place(PLACE), tenant, brand, PLACE),
            )
            ModelReadyViewInstaller(_Client(connection)).install()
        self.runner = DataPlaneRunner(
            self.config,
            source=MongoSource(self.config, database={"orders": self.orders}),
            raw_loader=_RawLoader(self.connect),
            canonical_store=self.store,
        )
        monkeypatch.setattr(DataPlaneRunner, "from_env", lambda: self.runner)
        monkeypatch.setattr(DataPlaneConfig, "from_env", lambda: self.config)
        monkeypatch.setattr(backfill, "PsycopgCanonicalStore", lambda _config: self.store)

    def order(self, offset: int, amount: int = 100, suffix: str = "") -> str:
        source_id = f"order-{offset:03d}{suffix}"
        self.orders.documents[source_id] = {
            "_id": source_id, "orderId": source_id, "merchant": MERCHANT, "place": PLACE,
            "state": "TRADE_SUCCESS", "amount": amount, "currency": "TWD",
            "payment": {"payGateway": "linepay"},
            "createdAt": _at(offset, 2), "updatedAt": _at(offset, 3),
        }
        return source_id

    def sql(self, statement: str, *params: Any) -> list[tuple[Any, ...]]:
        with self.connect() as connection:
            cursor = connection.execute(statement, params)
            return cursor.fetchall() if cursor.description else []

    def historical_run(
        self, window: BackfillWindow, *, days_ago: int, limit: int | None = None, **state: Any
    ) -> str:
        """Run the real pipeline, then age its rows and give the run its recorded state."""
        run_id = str(uuid4())
        self.runner.run_partition(
            SourceKind.ORDERS, window, resume=False, limit=limit, run_id=run_id
        )
        age = timedelta(days=days_ago)
        self.sql(
            "UPDATE core.transactions SET observation_time = observation_time - %s, "
            "ingested_at = ingested_at - %s WHERE transaction_id IN "
            "(SELECT canonical_id FROM data_plane.canonical_lineage WHERE run_id = %s)",
            age, age, run_id,
        )
        self.sql(
            "UPDATE data_plane.canonical_lineage SET projected_at = projected_at - %s WHERE run_id = %s",
            age, run_id,
        )
        assignments = "".join(f", {name} = %s" for name in state)
        self.sql(
            "UPDATE data_plane.ingestion_runs SET started_at = started_at - %s, "
            f"finished_at = finished_at - %s{assignments} WHERE run_id = %s",
            age, age, *state.values(), run_id,
        )
        return run_id

    def cli(self, first: int, end: int, *extra: str, days: int | None = None) -> int:
        span = end - first if days is None else days
        return backfill.main([
            "--kind", "orders", "--start", _at(first).isoformat(), "--end", _at(end).isoformat(),
            "--partition-days", str(span), "--max-partitions", str(-(-(end - first) // span)),
            "--no-resume", *extra,
        ])

    def settle(self, run_id: str, first: int, end: int, *listed_with: str) -> int:
        return self.cli(first, end, *settle_args(run_id, *listed_with))

    def unsettled(self) -> set[str]:
        return {str(row[0]) for row in self.sql(
            "SELECT run_id FROM data_plane.ingestion_runs WHERE source_kind = 'orders' EXCEPT "
            "SELECT run_id FROM model_ready.order_run_settlements"
        )}

    def eligible(self) -> list[date]:
        return [row[0] for row in self.sql(
            "SELECT date FROM model_ready.forecast_training_view WHERE is_training_eligible ORDER BY date"
        )]

    def clocks(self) -> dict[str, tuple[Any, ...]]:
        return {row[0]: row[1:] for row in self.sql(
            "SELECT source_transaction_id, observation_time, ingested_at, net_amount "
            "FROM core.transactions"
        )}

    def runs(self, *run_ids: str) -> list[tuple[Any, ...]]:
        return self.sql(
            "SELECT * FROM data_plane.ingestion_runs WHERE run_id = ANY(%s::uuid[]) ORDER BY run_id",
            list(run_ids),
        )

    def lineage(self) -> list[tuple[Any, ...]]:
        return self.sql(
            "SELECT source_snapshot_id, run_id, content_sha256, projected_at "
            "FROM data_plane.canonical_lineage ORDER BY source_snapshot_id"
        )

    def approvals(self) -> list[tuple[Any, ...]]:
        return self.sql("SELECT run_id::text FROM model_ready.order_run_settlement_approvals")


def settle_args(*run_ids: str, approver: str = "approver") -> list[str]:
    return [
        *(option for run_id in run_ids for option in ("--settle-run", run_id)),
        "--settlement-reason", "SIMULATED: this run can never succeed",
        "--settlement-evidence", "https://example.invalid/actions/runs/1",
        "--settlement-approved-by", approver,
        "--settlement-approved-at", (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        "--settlement-recorded-by", "operator",
    ]


@pytest.fixture
def plane(intake_blank_db, monkeypatch) -> Plane:
    return Plane(intake_blank_db, monkeypatch)


RUNNING = {
    "status": "RUNNING", "reconciled": False, "partition_complete": False, "processed_count": 0,
    "valid_loaded": 0, "finished_at": None, "final_cursor": None, "source_checksum": None,
    "raw_checksum": None, "canonical_checksum": None,
}
FAILED = {name: value for name, value in RUNNING.items() if name != "finished_at"} | {
    "status": "FAILED", "error_type": "CursorNotFound",
}
LEGACY = {"window_start": None, "window_end": None}


def _aged(state: dict[str, Any]) -> dict[str, Any]:
    # finished_at is already assigned by historical_run; NULL needs its own update.
    return {name: value for name, value in state.items() if name != "finished_at"}


def _running(plane: Plane, window: BackfillWindow, *, limit: int, days_ago: int = 10, **extra: Any) -> str:
    run_id = plane.historical_run(window, days_ago=days_ago, limit=limit, **_aged(RUNNING), **extra)
    plane.sql("UPDATE data_plane.ingestion_runs SET finished_at = NULL WHERE run_id = %s", run_id)
    return run_id


def _failed_reconciliation(plane: Plane, window: BackfillWindow, *, valid: int, days_ago: int) -> str:
    """Earlier code counted only its own lineage, so a replay never reconciled."""
    return plane.historical_run(
        window, days_ago=days_ago, status="RECONCILIATION_FAILED", reconciled=False,
        valid_loaded=valid, **LEGACY,
    )


def _stranded_history(plane: Plane) -> dict[str, tuple[str, int, int]]:
    """Every dev shape: name -> (run, first and end day of the reread that proves it)."""
    for offset in range(DAYS):
        plane.order(offset)
    legacy = plane.historical_run(_window(0, 10), days_ago=12, **LEGACY)
    running_legacy = _running(plane, _window(12, 19), limit=3, days_ago=11, **LEGACY)
    return {
        "legacy": (legacy, 0, 11),
        # 9903ec60: everything it read was already owned by an earlier run.
        "reconciliation_replay": (
            _failed_reconciliation(plane, _window(3, 8), valid=0, days_ago=10), 3, 8,
        ),
        # a6a6ee0e: part of what it read is its own.
        "reconciliation_owned": (
            _failed_reconciliation(plane, _window(10, 19), valid=6, days_ago=9), 10, 19,
        ),
        # 4d1e4c36: legacy bounds, so the reread must include the label's last day.
        "running_legacy": (running_legacy, 12, 20),
        # d665b471: failed after projecting one batch; its counters stayed zero.
        "failed_projected": (
            plane.historical_run(_window(19, 28), days_ago=8, limit=4, **FAILED), 19, 28,
        ),
        # 80c261e1: stopped before projecting anything.
        "running_empty": (_running(plane, _window(26, 35), limit=1, days_ago=7), 26, 35),
    }


def test_stranded_runs_block_forecast_until_each_is_reread_and_approved(plane: Plane, capsys) -> None:
    stranded = _stranded_history(plane)
    before_runs = plane.runs(*(run for run, *_ in stranded.values()))
    before_clocks, before_lineage = plane.clocks(), plane.lineage()
    owned = dict(plane.sql(
        "SELECT run_id::text, count(*) FROM data_plane.canonical_lineage GROUP BY run_id"
    ))
    assert owned.get(stranded["reconciliation_replay"][0]) is None
    assert owned[stranded["reconciliation_owned"][0]] == 6
    assert owned[stranded["running_legacy"][0]] == 3
    assert owned[stranded["failed_projected"][0]] == 4

    # Complete clean daily rereads prove every day, yet nothing may train while
    # any run of the source is unsettled.
    assert plane.cli(0, DAYS, days=1) == 0
    assert plane.unsettled() == {run for run, *_ in stranded.values()}
    assert plane.eligible() == []

    # A clean covering reread settles the clean legacy run by the existing
    # rule, but the same rereads never settle the others without an approval.
    for _run, first, end in stranded.values():
        assert plane.cli(first, end) == 0
    # Rereads of a stranded run's exact window wait with it.
    needs_approval = {run for name, (run, *_) in stranded.items() if name != "legacy"}
    assert needs_approval <= plane.unsettled()
    assert stranded["legacy"][0] not in plane.unsettled()
    assert plane.eligible() == []

    for name, (run, first, end) in stranded.items():
        if name == "legacy":
            continue
        assert plane.eligible() == []
        capsys.readouterr()
        assert plane.settle(run, first, end) == 0
        receipt = json.loads(capsys.readouterr().out.split(backfill.BACKFILL_RECEIPT_PREFIX, 1)[1])
        assert receipt["settlement"]["run_id"] == run
        assert receipt["settlement"]["completion_run_id"] == receipt["runs"][0]["run_id"]
        assert receipt["settlement"]["projected_records_reread"] == owned.get(run, 0)
        assert (receipt["settlement"]["reproduced_source_checksum"] is not None) is (
            name.startswith("reconciliation")
        )
    assert plane.unsettled() == set()
    expected = [FIRST_DAY + timedelta(days=offset) for offset in range(28, DAYS)]
    assert plane.eligible() == expected

    # Original runs and lineage are untouched, and existing orders kept their clocks.
    assert plane.runs(*(run for run, *_ in stranded.values())) == before_runs
    after_lineage = plane.lineage()
    assert set(before_lineage) <= set(after_lineage)
    after_clocks = plane.clocks()
    assert {key: after_clocks[key] for key in before_clocks} == before_clocks

    # The audit record names the run, reason, approver, time and evidence, and
    # nothing is usable before it was recorded.
    rows = plane.sql(
        "SELECT approval.run_id::text, reason, evidence_ref, approved_by, recorded_by, "
        "approved_at <= recorded_at, settlement.finished_at >= recorded_at "
        "FROM model_ready.order_run_settlement_approvals AS approval "
        "JOIN model_ready.order_run_settlements AS settlement "
        "ON settlement.run_id = approval.run_id AND settlement.eof_run_id = approval.completion_run_id"
    )
    assert {row[0] for row in rows} == needs_approval
    assert {row[1:] for row in rows} == {(
        "SIMULATED: this run can never succeed", "https://example.invalid/actions/runs/1",
        "approver", "operator", True, True,
    )}
    # Orders projected by a settled run become available only with its settlement.
    run = stranded["failed_projected"][0]
    assert plane.sql(
        "SELECT bool_and(day.label_maturity_time >= approval.recorded_at) "
        "FROM model_ready.forecast_training_view AS day, "
        "model_ready.order_run_settlement_approvals AS approval "
        "WHERE approval.run_id = %s AND day.date BETWEEN %s AND %s",
        run, FIRST_DAY + timedelta(days=19), FIRST_DAY + timedelta(days=22),
    ) == [(True,)]

    # Reading the same content once more changes no clock, lineage or verdict.
    assert plane.cli(0, DAYS, days=1) == 0
    assert plane.clocks() == after_clocks
    assert plane.lineage() == after_lineage
    assert plane.eligible() == expected

    # Revoking one settlement closes the gate again and keeps the record.
    revoke = ["--revoke-settlement", run, "--settlement-reason", "rollback",
              "--settlement-recorded-by", "operator"]
    assert backfill.main(revoke) == 0
    assert run in plane.unsettled()
    assert plane.eligible() == []
    assert len(plane.approvals()) == len(needs_approval)
    with pytest.raises(RuntimeError, match="no active settlement"):
        backfill.main(revoke)
    assert plane.settle(run, 19, 28) == 0
    assert plane.eligible() == expected


def _receipt(capsys) -> dict[str, Any]:
    return json.loads(capsys.readouterr().out.split(backfill.BACKFILL_RECEIPT_PREFIX, 1)[1])


def _refused(plane: Plane, capsys, run: str, first: int, end: int, *listed_with: str) -> str:
    capsys.readouterr()
    before = plane.approvals()
    assert plane.settle(run, first, end, *listed_with) == 1
    receipt = _receipt(capsys)
    assert receipt["status"] == "SETTLEMENT_REFUSED"
    assert not {"settlement", "settlements"} & set(receipt)
    assert plane.approvals() == before
    assert run in plane.unsettled()
    return receipt["settlement_error"]


def test_a_run_whose_content_is_not_reproduced_stays_unsettled(plane: Plane, capsys) -> None:
    for offset in range(20):
        plane.order(offset)
    plane.historical_run(_window(0, 5), days_ago=12)
    replay = _failed_reconciliation(plane, _window(0, 5), valid=0, days_ago=10)
    failed = plane.historical_run(_window(5, 12), days_ago=9, limit=4, **FAILED)

    # An order arriving later in the same window is new content, not a mismatch.
    plane.order(2, suffix="-late")
    # A changed order is: its old content is no longer in the source.
    plane.order(1, amount=999)
    assert "reproduces 4 of the 5 records" in _refused(plane, capsys, replay, 0, 5)
    plane.order(1)
    assert plane.settle(replay, 0, 5) == 0

    # An order the failed run projected and the source later dropped or changed.
    kept = plane.orders.documents.pop("order-006")
    assert "1 of 4 records projected" in _refused(plane, capsys, failed, 5, 12)
    plane.orders.documents["order-006"] = {**kept, "amount": 101}
    assert "order-006" in _refused(plane, capsys, failed, 5, 12)
    plane.orders.documents["order-006"] = kept
    assert plane.settle(failed, 5, 12) == 0


def _interrupted_reread(plane: Plane, state: str) -> tuple[str, str, str]:
    """9903ec60's shape, and a whole-month reread of it that was cut off in turn."""
    for offset in range(33):
        plane.order(offset)
    plane.historical_run(_window(0, 31), days_ago=12)
    # Legacy bounds, and an earlier run already owned what it read.
    original = _failed_reconciliation(plane, _window(0, 31), valid=0, days_ago=10)
    late = plane.order(5, suffix="-late")
    if state == "RUNNING":
        interrupted = _running(plane, _window(0, 31), limit=None, days_ago=2)
    elif state == "FAILED":
        interrupted = plane.historical_run(_window(0, 31), days_ago=2, **FAILED)
    else:
        interrupted = plane.historical_run(
            _window(0, 31), days_ago=2, status=state, reconciled=False, valid_loaded=1
        )
    return original, interrupted, late


@pytest.mark.parametrize("state", ["RUNNING", "FAILED", "RECONCILIATION_FAILED"])
def test_a_32_day_reread_recovers_an_interrupted_whole_month_reread(
    plane: Plane, capsys, state: str
) -> None:
    original, interrupted, late = _interrupted_reread(plane, state)
    assert plane.sql(
        "SELECT source_id FROM data_plane.canonical_lineage WHERE run_id = %s", interrupted
    ) == [(late,)]
    before_runs, before_lineage, before_clocks = (
        plane.runs(original, interrupted), plane.lineage(), plane.clocks()
    )

    # A reread of the shared window settles neither run while only one is
    # listed, and the refusal names the run that is still in the way.
    for run, other in ((original, interrupted), (interrupted, original)):
        error = _refused(plane, capsys, run, 0, 31)
        assert f"does not admit run {run}:" in error
        assert error.endswith(f"not listed: {other}")

    # One day more is a window of its own, so it settles the interrupted reread.
    assert plane.settle(interrupted, 0, 32) == 0
    settlement = _receipt(capsys)["settlement"]
    assert (settlement["run_id"], settlement["run_status"]) == (interrupted, state)
    assert plane.unsettled() == {original}

    # That approval names the 32-day reread, so the original's own window still
    # needs the interrupted run listed: it is never added silently.
    assert _refused(plane, capsys, original, 0, 31).endswith(f"not listed: {interrupted}")
    assert plane.settle(original, 0, 31, interrupted) == 0
    receipt = _receipt(capsys)
    assert "settlement" not in receipt
    completion = receipt["runs"][0]["run_id"]
    assert [(row["run_id"], row["completion_run_id"]) for row in receipt["settlements"]] == [
        (original, completion), (interrupted, completion),
    ]
    assert all(set(row) == set(settlement) for row in receipt["settlements"])
    assert plane.unsettled() == set()
    # One audit record for each run and reread.
    assert sorted(plane.approvals()) == sorted([(original,), (interrupted,), (interrupted,)])

    assert plane.runs(original, interrupted) == before_runs
    assert set(before_lineage) <= set(plane.lineage())
    clocks = plane.clocks()
    assert {key: clocks[key] for key in before_clocks} == before_clocks


def test_runs_listed_together_are_settled_all_or_none(plane: Plane, capsys) -> None:
    original, interrupted, late = _interrupted_reread(plane, "FAILED")
    listed = (original, 0, 31, interrupted)

    # The original passes every check; the other's projected order changed.
    kept = plane.orders.documents[late]
    plane.orders.documents[late] = {**kept, "amount": 101}
    error = _refused(plane, capsys, *listed)
    assert f"1 of 1 records projected by run {interrupted}" in error
    assert plane.approvals() == []
    # Order does not matter: nothing recorded first survives either.
    assert f"projected by run {interrupted}" in _refused(plane, capsys, interrupted, 0, 31, original)
    plane.orders.documents[late] = kept

    # Every listed run passes its content checks, but the view refuses one.
    quarantine = str(uuid4())
    plane.sql(
        "INSERT INTO data_plane.quarantined_records (source_snapshot_id, source_kind, source_id, "
        "content_sha256, run_id, partition_key, reason_code, reason_detail) "
        "VALUES (%s, 'orders', 'order-x', 'x', %s, 'k', 'INVALID_AMOUNT', 'SIMULATED')",
        quarantine, interrupted,
    )
    assert "be quarantined" in _refused(plane, capsys, *listed)
    plane.sql(
        "DELETE FROM data_plane.quarantined_records WHERE source_snapshot_id = %s", quarantine
    )
    assert plane.approvals() == []

    assert plane.settle(*listed) == 0
    assert plane.unsettled() == set()

    # Withdrawing one of them reopens the window they were settled in.
    assert backfill.main([
        "--revoke-settlement", interrupted, "--settlement-reason", "rollback",
        "--settlement-recorded-by", "operator",
    ]) == 0
    assert {original, interrupted} <= plane.unsettled()
    assert _refused(plane, capsys, original, 0, 31).endswith(f"not listed: {interrupted}")
    assert plane.settle(*listed) == 0
    assert plane.unsettled() == set()


def test_running_quarantined_or_uncovered_runs_stay_unsettled(plane: Plane, capsys) -> None:
    for offset in range(20):
        plane.order(offset)
    succeeded = plane.historical_run(_window(0, 5), days_ago=12)
    executing = _running(plane, _window(5, 9), limit=2, days_ago=0)
    legacy = _running(plane, _window(9, 12), limit=2, days_ago=9, **LEGACY)
    dirty = plane.historical_run(_window(13, 16), days_ago=8, limit=2, **FAILED)

    capsys.readouterr()
    assert plane.settle(succeeded, 0, 5) == 1
    assert "Only an unsuccessful orders run" in capsys.readouterr().out

    assert "still be executing" in _refused(plane, capsys, executing, 5, 9)
    # The legacy label does not say when its last day ended.
    assert "whole window" in _refused(plane, capsys, legacy, 9, 12)
    assert plane.settle(legacy, 9, 13) == 0

    plane.sql(
        "INSERT INTO data_plane.quarantined_records (source_snapshot_id, source_kind, source_id, "
        "content_sha256, run_id, partition_key, reason_code, reason_detail) "
        "VALUES (%s, 'orders', 'order-x', 'x', %s, 'k', 'INVALID_AMOUNT', 'SIMULATED')",
        uuid4(), dirty,
    )
    assert "quarantined" in _refused(plane, capsys, dirty, 13, 16)

    # A reread that is itself incomplete proves nothing.
    assert plane.cli(13, 16, *settle_args(dirty), "--max-records", "1") == 1
    assert dirty in plane.unsettled()


def test_a_settlement_ends_when_the_run_or_its_proof_changes(plane: Plane) -> None:
    import psycopg

    for offset in range(12):
        plane.order(offset)
    run = _running(plane, _window(0, 6), limit=3)
    assert plane.settle(run, 0, 6) == 0
    # Its legacy label names one day more than the reread covers, so only the
    # reproduced checksum settles this run.
    replay = _failed_reconciliation(plane, _window(6, 12), valid=6, days_ago=9)
    assert plane.settle(replay, 6, 12) == 0
    assert plane.unsettled() == set()
    late = (
        "INSERT INTO data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, "
        "content_sha256, run_id, tenant_id, canonical_table, canonical_id) "
        "SELECT gen_random_uuid(), 'orders', 'late', 'x', run_id, "
        "(SELECT tenant_id FROM core.tenants), 'core.transactions', gen_random_uuid() "
        "FROM data_plane.ingestion_runs WHERE run_id = %s"
    )
    changes = (
        # The run was alive after all: it moved on, or projected another record.
        ("UPDATE data_plane.ingestion_runs SET status = 'FAILED', finished_at = now() WHERE run_id = %s", run),
        (late, run),
        # The approval record or the reread no longer carries the full proof.
        ("UPDATE model_ready.order_run_settlement_approvals SET reread_snapshot_ids = "
         "reread_snapshot_ids[2:] WHERE run_id = %s", run),
        ("UPDATE data_plane.ingestion_runs SET reconciled = FALSE WHERE run_id = (SELECT "
         "completion_run_id FROM model_ready.order_run_settlement_approvals WHERE run_id = %s)", run),
        # The checksum approved as reproduced is not, or no longer, the run's own.
        ("UPDATE data_plane.ingestion_runs SET source_checksum = repeat('f', 64) WHERE run_id = %s", replay),
        ("UPDATE data_plane.ingestion_runs SET source_checksum = NULL WHERE run_id = %s", replay),
        ("UPDATE model_ready.order_run_settlement_approvals SET reproduced_source_checksum = "
         "repeat('f', 64) WHERE run_id = %s", replay),
    )
    for statement, value in changes:
        with plane.connect() as connection, connection.transaction(force_rollback=True):
            connection.execute(statement, (value,))
            assert connection.execute(
                "SELECT count(*) FROM model_ready.order_run_settlements WHERE run_id = %s", (value,)
            ).fetchone() == (0,)
    assert plane.unsettled() == set()
    # A NULL member would keep the reread's size right while hiding a gap.
    with pytest.raises(psycopg.errors.CheckViolation, match="reread_snapshot_ids"):
        plane.sql(
            "UPDATE model_ready.order_run_settlement_approvals SET reread_snapshot_ids = "
            "reread_snapshot_ids[2:] || NULL::uuid WHERE run_id = %s", run,
        )
    assert plane.unsettled() == set()


def test_settlement_options_are_checked_before_any_read(plane: Plane, capsys) -> None:
    run = str(uuid4())
    complete = settle_args(run)
    base = ["--kind", "orders", "--start", "2026-01-01", "--end", "2026-01-03", "--partition-days", "2"]
    for argv, message in (
        ([*base, "--no-resume", *settle_args(run, approver=" Operator ")], "other than its recorder"),
        ([*base, *complete], "--no-resume"),
        ([*base, "--no-resume", *complete[:-2]], "every --settlement-* option"),
        ([*base, "--no-resume", "--kind", "place", *complete], "exactly --kind orders"),
        ([*base[:-1], "1", "--no-resume", *complete], "one window"),
        ([*base, "--no-resume", *settle_args(run, str(uuid4()), run.upper())], "more than once"),
        (["--revoke-settlement", run], "--settlement-reason"),
        ([], "--kind, --start, --end"),
    ):
        with pytest.raises(SystemExit) as refused:
            backfill.main(argv)
        assert refused.value.code == 2
        assert message in capsys.readouterr().err
    assert plane.sql("SELECT count(*) FROM data_plane.ingestion_runs") == [(0,)]


def _record(
    connection: Any, run_id: str, first: str, end: str = "", *, started: datetime, **state: Any
) -> None:
    row = {
        "run_id": run_id, "source_database": "fongniao_prod", "source_kind": "orders",
        "partition_key": f"{first}__{end}", "status": "SUCCEEDED", "reconciled": True,
        "partition_complete": True, "processed_count": 0, "valid_loaded": 0,
        "window_start": f"{first}T00:00:00Z", "window_end": f"{end}T00:00:00Z",
        "started_at": started, "finished_at": started + timedelta(minutes=1),
    } | state
    connection.execute(
        f"INSERT INTO data_plane.ingestion_runs ({', '.join(row)}) "
        f"VALUES ({', '.join(['%s'] * len(row))})", list(row.values()),
    )


def test_the_dev_reread_plan_settles_every_recorded_dev_run(plane: Plane) -> None:
    """Replay dev's run shapes (from Actions logs) and the delivered plan.

    Run-level only: no dev order content is available here, so whether a reread
    really reproduces a run's content is decided in dev by settle_order_run.
    """
    runs = json.loads((EVIDENCE_DIR / "dev-orders-runs.json").read_text())["runs"]
    document = json.loads((EVIDENCE_DIR / "reread-plan.json").read_text())
    plan, recent = document["steps"], document["day_proofs"][0]

    def counts() -> tuple[int, int]:
        total = plane.sql("SELECT count(*) FROM data_plane.ingestion_runs")[0][0]
        return total, total - len(plane.unsettled())

    def geographic_days() -> tuple[Any, ...]:
        return plane.sql(
            "SELECT min(partition_date), max(partition_date), count(*) "
            "FROM model_ready.geographic_order_utc_days"
        )[0]

    with plane.connect() as connection:
        for run in runs:
            clean = run["status"] == "SUCCEEDED"
            ended = run["status"] != "RUNNING"
            started = datetime.fromisoformat(run["started_at"])
            read_to_eof = clean or run["status"] == "RECONCILIATION_FAILED"
            state = {
                "status": run["status"], "reconciled": clean, "partition_complete": read_to_eof,
                "processed_count": run["processed"], "valid_loaded": run["processed"] if clean else 0,
                "source_checksum": "0" * 64 if read_to_eof else None,
            }
            if not run["recorded_window"]:
                state |= LEGACY
            if not ended:
                state["finished_at"] = None
            _record(connection, run["run_id"] or str(uuid4()), *run["partition_key"].split("__"),
                    started=started, **state)
    # The state the 2026-12-20 diagnosis reported, then the three daily runs since.
    # d665b471 failed after projecting (one record stands for its 4,190 here).
    projected = str(uuid4())
    plane.sql(
        "INSERT INTO data_plane.canonical_lineage (source_snapshot_id, source_kind, source_id, "
        "content_sha256, run_id, tenant_id, canonical_table, canonical_id, projected_at) "
        "SELECT %s, 'orders', 'SIMULATED', 'x', run_id, (SELECT tenant_id FROM core.tenants), "
        "'core.transactions', gen_random_uuid(), started_at "
        "FROM data_plane.ingestion_runs WHERE status = 'FAILED'", projected,
    )
    since = "DELETE FROM data_plane.ingestion_runs WHERE started_at >= '2026-12-21Z'"
    with plane.connect() as connection, connection.transaction(force_rollback=True):
        connection.execute(since)
        assert connection.execute(
            "SELECT (SELECT count(*) FROM data_plane.ingestion_runs), "
            "(SELECT count(DISTINCT run_id) FROM model_ready.order_run_settlements)"
        ).fetchone() == (312, 223)
    assert counts() == (315, 223)
    assert geographic_days()[2] == 0

    stranded = {step["settles"][0] for step in plan if step["kind"] == "approved_settlement"}
    assert stranded == {run["run_id"] for run in runs if run["status"] != "SUCCEEDED"}
    rereads: dict[str, str] = {}
    with plane.connect() as connection:
        for number, step in enumerate(plan):
            run_id = str(uuid4())
            started = datetime(2026, 12, 25, tzinfo=UTC) + timedelta(hours=number)
            _record(connection, run_id, step["start"], step["end"], started=started,
                    processed_count=1, valid_loaded=1)
            if step["kind"] == "approved_settlement":
                rereads[step["settles"][0]] = run_id
    # Rereads alone settle all clean legacy work and none of the stranded runs.
    assert plane.unsettled() - set(rereads.values()) == stranded
    for run_id, completion in rereads.items():
        assert run_id in plane.unsettled()
        plane.sql(
            "INSERT INTO model_ready.order_run_settlement_approvals (run_id, completion_run_id, "
            "run_status, run_processed_count, run_finished_at, completion_finished_at, "
            "reproduced_source_checksum, reread_snapshot_ids, reason, evidence_ref, approved_by, "
            "approved_at, recorded_by) SELECT run.run_id, reread.run_id, run.status, "
            "run.processed_count, run.finished_at, reread.finished_at, run.source_checksum, "
            "ARRAY[%s::uuid], 'SIMULATED', 'SIMULATED', 'approver', now() - interval '1 minute', 'operator' "
            "FROM data_plane.ingestion_runs AS run, data_plane.ingestion_runs AS reread "
            "WHERE run.run_id = %s AND reread.run_id = %s", projected, run_id, completion,
        )
        assert run_id not in plane.unsettled()
    assert counts() == (315 + len(plan), 315 + len(plan))
    # The day windows dev already read now count; the recent days still need
    # their own rereads, since a longer window proves no single day.
    assert geographic_days() == (date(2026, 3, 10), date(2026, 10, 13), 218)

    def read_days(first: datetime, end: datetime) -> None:
        with plane.connect() as connection:
            for offset, window in enumerate(backfill._windows(
                first, end, partition_days=1, max_partitions=(end - first).days
            )):
                window = window.with_orders_business_day_key()
                _record(connection, str(uuid4()), *window.partition_key.split("__"),
                        started=datetime(2026, 12, 28, tzinfo=UTC) + timedelta(minutes=2 * offset),
                        partition_key=window.partition_key,
                        window_start=window.start, window_end=window.end)

    first, end = (datetime.fromisoformat(recent[name]) for name in ("start", "end"))
    read_days(first, end)
    assert plane.unsettled() == set()
    assert geographic_days() == (date(2026, 3, 10), date(2026, 12, 22), 288)

    # Why the plan reads Taipei days: a UTC day window carries the same label
    # as the legacy daily run of that day, which then vetoes it.
    read_days(datetime(2026, 12, 21, tzinfo=UTC), datetime(2026, 12, 22, tzinfo=UTC))
    assert len(plane.unsettled()) == 1
