"""Settle stranded orders runs through the real backfill CLI, store and views.

SIMULATED data only. An isolated PostgreSQL holds the real control schema and
the installed model-ready views; a small in-memory collection stands in for the
source and a merge-by-snapshot loader for dlt. The stranded runs reproduce the
four shapes found in dev on 2026-12-20: reconciliation failures with and
without records of their own, and runs left RUNNING, plus a failure that had
already projected records.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from apps.data_platform.config import DataPlaneConfig
from apps.data_platform.contracts import (
    BackfillWindow,
    QuarantineReason,
    SourceEnvelope,
    SourceKind,
)
from apps.data_platform.dlt_runtime import RawLoadResult
from apps.data_platform.identifiers import (
    brand_id_for_merchant,
    snapshot_id_for_content,
    store_id_for_place,
    tenant_id_for_merchant,
    transaction_id_for_source,
)
from apps.data_platform.mapping import SourceContractError, project_transaction
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.source import MongoSource
from apps.data_platform.store import PsycopgCanonicalStore, _PostgresLookup
from models.model_ready.contracts import MODEL_SPECS
from models.model_ready.storage import PostgresModelReadySource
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


def _measured(connection: Any) -> dict[int, tuple[Any, ...]]:
    """Day offset -> (snapshots read, confidence, eligible, reason)."""
    return {
        (day - FIRST_DAY).days: tuple(rest)
        for day, *rest in connection.execute(
            "SELECT date, cardinality(source_snapshot_ids), confidence, is_training_eligible, "
            "exclusion_reason FROM model_ready.forecast_training_view ORDER BY date"
        ).fetchall()
    }


def _daily_run(connection: Any, offset: int) -> str:
    [(run_id,)] = connection.execute(
        "SELECT run_id::text FROM data_plane.ingestion_runs WHERE window_start = %s AND window_end = %s",
        (_at(offset), _at(offset + 1)),
    ).fetchall()
    return run_id


ELIGIBLE = range(28, DAYS)
MISMATCH = "SOURCE_DIGEST_MISMATCH"


def test_forecast_confidence_is_measured_from_the_digests_the_pipeline_recorded(plane: Plane) -> None:
    for offset in range(DAYS):
        plane.order(offset)
        plane.order(offset, suffix="-b")
    assert plane.cli(0, DAYS, days=1) == 0
    spec = MODEL_SPECS["forecastops"]
    clean = {offset: (58, 1.0, True, None) for offset in ELIGIBLE}
    with plane.connect() as connection:
        source = PostgresModelReadySource(_Client(connection))

        def eligible_rows() -> dict[int, tuple[Any, ...]]:
            rows = _measured(connection)
            return {offset: rows[offset] for offset in ELIGIBLE}

        assert eligible_rows() == clean
        inventory = source.inventory(spec)
        assert inventory.ready and inventory.blocked_reason is None
        assert inventory.quality_measured_row_count == inventory.labeled_row_count == len(ELIGIBLE)

        set_run = "UPDATE data_plane.ingestion_runs SET {} WHERE run_id = %s"
        set_lineage = "UPDATE data_plane.canonical_lineage SET {} WHERE run_id = %s AND source_id LIKE '%%-b'"
        # Run 2 is read by target days up to 30: exactly the 28 days before them.
        unknown = {**clean, **{offset: (58, None, True, None) for offset in (28, 29, 30)}}
        refuted = {**clean, **{offset: (58, 56 / 58, False, MISMATCH) for offset in (28, 29, 30)}}
        for change, expected in (
            # Any one absent digest is unknown, even beside two that disagree.
            (set_run.format("source_checksum = NULL"), unknown),
            (set_run.format("raw_checksum = NULL"), unknown),
            (set_run.format("canonical_checksum = NULL"), unknown),
            (set_run.format("canonical_checksum = ''"), unknown),
            (set_run.format("raw_checksum = repeat('f', 64), canonical_checksum = NULL"), unknown),
            (set_lineage.format("content_sha256 = ''"), unknown),
            (set_run.format("source_checksum = repeat('f', 64)"), refuted),
            (set_run.format("raw_checksum = repeat('f', 64)"), refuted),
            (set_run.format("canonical_checksum = repeat('f', 64)"), refuted),
            # Three equal digests which the run's own complete lineage refutes.
            (set_run.format(
                "source_checksum = repeat('f', 64), raw_checksum = repeat('f', 64), "
                "canonical_checksum = repeat('f', 64)"), refuted),
            (set_lineage.format("content_sha256 = repeat('f', 64)"), refuted),
        ):
            with connection.transaction(force_rollback=True):
                connection.execute(change, (_daily_run(connection, 2),))
                assert eligible_rows() == expected, change

        # Nothing measured: loadable, never ready, and no other signal stands in.
        with connection.transaction(force_rollback=True):
            connection.execute("UPDATE data_plane.ingestion_runs SET raw_checksum = NULL")
            unmeasured = source.inventory(spec)
            assert unmeasured.loadable and not unmeasured.ready
            assert unmeasured.quality_measured_row_count == 0
            assert unmeasured.blocked_reason == "MODEL_READY_QUALITY_UNMEASURED"
        # A transaction without lineage has no source to match at all.
        with connection.transaction(force_rollback=True):
            connection.execute(
                "DELETE FROM data_plane.canonical_lineage WHERE run_id = %s AND source_id LIKE '%%-b'",
                (_daily_run(connection, 2),),
            )
            assert eligible_rows()[30] == (57, None, False, "PRIOR_SOURCE_NOT_COMPLETE")
        # Every source refuted is a measured zero, not an unknown.
        with connection.transaction(force_rollback=True):
            connection.execute("UPDATE data_plane.ingestion_runs SET raw_checksum = repeat('f', 64)")
            assert eligible_rows() == {offset: (58, 0.0, False, MISMATCH) for offset in ELIGIBLE}


def test_forecast_confidence_of_a_snapshot_reread_by_another_day(plane: Plane) -> None:
    """Lineage keeps the first reader, so the second run's members cannot be restored."""
    for offset in range(DAYS):
        plane.order(offset)
    # Created on day 5 and updated on day 8: both daily windows select it, unchanged.
    plane.orders.documents["order-005"]["updatedAt"] = _at(8, 3)
    assert plane.cli(0, DAYS, days=1) == 0
    with plane.connect() as connection:
        first, second = _daily_run(connection, 5), _daily_run(connection, 8)
        assert connection.execute(
            "SELECT run.processed_count, count(*) FROM data_plane.ingestion_runs AS run "
            "JOIN data_plane.canonical_lineage AS lineage USING (run_id) "
            "WHERE run_id = %s GROUP BY 1", (second,),
        ).fetchone() == (2, 1)
        # One snapshot read twice counts once, and incomplete members refute nothing.
        assert _measured(connection)[30] == (29, 1.0, True, None)
        tamper = "UPDATE data_plane.canonical_lineage SET content_sha256 = repeat('f', 64) WHERE run_id = %s"
        with connection.transaction(force_rollback=True):
            connection.execute(tamper, (first,))
            assert _measured(connection)[30] == (29, 28 / 29, False, MISMATCH)
        # The documented limit: a change in the second run's own record is not
        # recomputable. Its three recorded digests are still compared.
        with connection.transaction(force_rollback=True):
            connection.execute(tamper, (second,))
            assert _measured(connection)[30] == (29, 1.0, True, None)
        with connection.transaction(force_rollback=True):
            connection.execute(
                "UPDATE data_plane.ingestion_runs SET raw_checksum = repeat('f', 64) WHERE run_id = %s",
                (second,),
            )
            assert _measured(connection)[30] == (29, 28 / 29, False, MISMATCH)


def test_forecast_confidence_of_an_approved_run_uses_its_eof_digests(plane: Plane) -> None:
    for offset in range(DAYS):
        plane.order(offset)
    failed = plane.historical_run(_window(0, 10), days_ago=9, limit=4, **FAILED)
    assert plane.cli(0, DAYS, days=1) == 0
    # Unapproved: its four records have neither digests of their own nor a proof.
    with plane.connect() as connection:
        assert _measured(connection)[28] == (29, None, False, "PRIOR_SOURCE_NOT_COMPLETE")
        # Day 32 reads none of those records, only days its window leaves unproven.
        assert _measured(connection)[32] == (29, 1.0, False, "PRIOR_SOURCE_NOT_COMPLETE")
    assert plane.settle(failed, 0, 10) == 0
    with plane.connect() as connection:
        assert connection.execute(
            "SELECT source_checksum, raw_checksum, canonical_checksum "
            "FROM data_plane.ingestion_runs WHERE run_id = %s", (failed,),
        ).fetchone() == (None, None, None)
        measured = _measured(connection)
        assert {measured[offset] for offset in ELIGIBLE} == {(29, 1.0, True, None)}
        change = (
            "UPDATE data_plane.ingestion_runs SET raw_checksum = {} WHERE run_id = "
            "(SELECT completion_run_id FROM model_ready.order_run_settlement_approvals)"
        )
        with connection.transaction(force_rollback=True):
            connection.execute(change.format("NULL"))
            assert _measured(connection)[28] == (29, None, True, None)
            assert _measured(connection)[32] == (29, 1.0, True, None)
        with connection.transaction(force_rollback=True):
            connection.execute(change.format("repeat('f', 64)"))
            assert _measured(connection)[28] == (29, 25 / 29, False, MISMATCH)
            assert _measured(connection)[32] == (29, 1.0, True, None)


def test_forecast_confidence_never_admits_quarantined_partial_or_empty_reads(plane: Plane) -> None:
    for offset in range(DAYS + 1):
        if offset != 3:  # Day 3's run reads nothing.
            plane.order(offset)
    plane.order(5, suffix="-bad")
    plane.orders.documents["order-005-bad"]["place"] = "SIMULATED-unknown-place"
    plane.order(DAYS, suffix="-b")
    assert plane.cli(0, DAYS, days=1) == 0
    with plane.connect() as connection:
        empty, dirty = (
            connection.execute(
                "SELECT status, processed_count, quarantined_count, source_checksum = raw_checksum, "
                "raw_checksum = canonical_checksum FROM data_plane.ingestion_runs WHERE run_id = %s",
                (_daily_run(connection, offset),),
            ).fetchone()
            for offset in (3, 5)
        )
        assert empty == ("SUCCEEDED", 0, 0, True, True)
        assert dirty == ("SUCCEEDED", 2, 1, True, False)
        measured = _measured(connection)
        # An empty batch agrees with itself but is no day of history.
        assert 3 not in measured
        assert measured[4] == (4, 1.0, False, "INSUFFICIENT_28_DAY_HISTORY")
        # The quarantined day: canonical content is not what the source held.
        assert measured[5][1:] == (4 / 5, False, "SOURCE_RUN_NOT_COMPLETE")
        assert measured[30][1:3] == (27 / 28, False)
        assert not any(row[2] for row in measured.values())
    # An unfinished page agrees with its own digests, yet proves no whole day.
    plane.historical_run(_window(DAYS, DAYS + 1), days_ago=0, limit=1)
    with plane.connect() as connection:
        assert _measured(connection)[DAYS] == (29, 1.0, False, "SOURCE_RUN_NOT_COMPLETE")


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


class _ConcurrentInsertRefused(RuntimeError):
    """Caller rejected an upsert because the transaction row already existed."""


class _CallerRollbackSentinel(RuntimeError):
    """Sentinel used to force rollback of the caller's outer transaction."""


def _order_envelope(
    run_id: str,
    source_id: str,
    *,
    amount: Decimal,
    observed_at: datetime,
    source_kind: SourceKind = SourceKind.ORDERS,
    event_time: datetime | None = None,
) -> SourceEnvelope:
    timestamp = event_time or _at(1, 2)
    payment_time = timestamp + timedelta(minutes=5)
    if source_kind is SourceKind.ORDERS:
        document: dict[str, Any] = {
            "_id": source_id,
            "orderId": source_id,
            "merchant": MERCHANT,
            "place": PLACE,
            "state": "TRADE_SUCCESS",
            "amount": str(amount),
            "currency": "TWD",
            "payment": {"payGateway": "linepay"},
            "createdAt": timestamp,
            "updatedAt": payment_time,
        }
    elif source_kind is SourceKind.TRANSACTION:
        document = {
            "_id": source_id,
            "orderId": source_id,
            "merchant": MERCHANT,
            "place": PLACE,
            "status": "succeeded",
            "amount": str(amount),
            "amountPaid": str(amount),
            "currency": "TWD",
            "payGateway": "linepay",
            "createdAt": timestamp,
            "updatedAt": payment_time,
        }
    else:
        raise ValueError(f"Unsupported synthetic source kind: {source_kind}")
    digest = hashlib.sha256(
        f"{source_kind.value}:{source_id}:{amount}".encode()
    ).hexdigest()
    snapshot_id = str(snapshot_id_for_content(source_kind.value, source_id, digest))
    return SourceEnvelope(
        source_kind=source_kind,
        source_id=source_id,
        source_document=document,
        source_updated_at=payment_time,
        observed_at=observed_at,
        source_snapshot_id=snapshot_id,
        content_sha256=digest,
        run_id=run_id,
    )


def _insert_external_transaction(
    conn: Any,
    tx_id: Any,
    store_id: Any,
    source_id: str,
    *,
    amount: Decimal,
    observation_time: datetime,
    ingested_at: datetime,
    source_system: str = "external_sql_writer",
) -> None:
    conn.execute(
        """
        INSERT INTO core.transactions (
            transaction_id, source_transaction_id, store_id, machine_id,
            member_id, event_time, observation_time, payment_time,
            gross_amount, discount_amount, net_amount, currency,
            payment_method, transaction_status, refund_of_transaction_id,
            price_schedule_id, promotion_id, source_system, ingested_at
        ) VALUES (
            %s, %s, %s, NULL, NULL, %s, %s, %s, %s, 0.00, %s, 'TWD',
            'cash', 'succeeded', NULL, NULL, NULL, %s, %s
        )
        """,
        (
            tx_id,
            source_id,
            store_id,
            observation_time,
            observation_time,
            observation_time,
            amount,
            amount,
            source_system,
            ingested_at,
        ),
    )


def _wait_for_pg_lock_waiter(plane: Plane, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with plane.connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM pg_locks AS l
                JOIN pg_stat_activity AS a ON a.pid = l.pid
                WHERE NOT l.granted
                  AND a.datname = current_database()
                  AND l.pid <> pg_backend_pid()
                LIMIT 1
                """
            ).fetchone()
        if row is not None:
            return
        time.sleep(0.02)
    raise TimeoutError("Timed out waiting for PostgreSQL lock waiter")


def _guarded_apply_new_order(
    plane: Plane,
    envelope: SourceEnvelope,
    *,
    observed: list[bool] | None = None,
    after_for_share: Callable[[], None] | None = None,
    rollback_after_upsert: bool = False,
) -> Any:
    results = observed if observed is not None else []
    with plane.connect() as connection, connection.transaction():
        guarded_store = PsycopgCanonicalStore(
            plane.config, connection_factory=lambda: nullcontext(connection)
        )
        real_upsert = guarded_store._upsert_transaction

        def guarded_upsert(conn: Any, env: SourceEnvelope, proj: Any) -> bool:
            existing = conn.execute(
                "SELECT ctid::text, observation_time, ingested_at "
                "FROM core.transactions WHERE transaction_id = %s FOR SHARE",
                (proj.transaction_id,),
            ).fetchone()
            assert existing is None
            if after_for_share is not None:
                after_for_share()
            inserted = real_upsert(conn, env, proj)
            results.append(inserted)
            if inserted is not True:
                raise _ConcurrentInsertRefused(
                    f"concurrent insert of stored order {proj.source_id!r}"
                )
            return inserted

        guarded_store._upsert_transaction = guarded_upsert  # type: ignore[method-assign]
        batch_result = guarded_store.apply_batch(
            envelope.source_kind, [envelope], partition_key="SIMULATED"
        )
        if rollback_after_upsert:
            raise _CallerRollbackSentinel("forced rollback after upsert")
        return batch_result


def test_upsert_transaction_distinguishes_first_insert_replay_update_and_authority_precedence(
    plane: Plane,
) -> None:
    run_id = str(uuid4())
    plane.store.begin_run(run_id, SourceKind.ORDERS, "SIMULATED", None, _at(1, 0))
    source_id = "SIMULATED-insert-result-001"
    tx_id = transaction_id_for_source(source_id)
    t1 = _at(1, 4)
    env1 = _order_envelope(run_id, source_id, amount=Decimal("100.00"), observed_at=t1)

    with plane.connect() as conn, conn.transaction():
        lookup = _PostgresLookup(conn)
        proj1 = project_transaction(env1, lookup)
        inserted = plane.store._upsert_transaction(conn, env1, proj1)
        plane.store._record_lineage(
            conn, env1, proj1.tenant_id, "core.transactions", proj1.transaction_id
        )
    assert inserted is True
    assert plane.sql(
        "SELECT source_kind, authority_rank, source_snapshot_id::text "
        "FROM data_plane.transaction_authority WHERE transaction_id = %s",
        tx_id,
    ) == [("orders", 1, env1.source_snapshot_id)]
    assert plane.sql(
        "SELECT source_snapshot_id::text, content_sha256 "
        "FROM data_plane.canonical_lineage WHERE source_id = %s",
        source_id,
    ) == [(env1.source_snapshot_id, env1.content_sha256)]

    # Age clocks so any unnecessary write is immediately visible.
    age = timedelta(days=5)
    plane.sql(
        "UPDATE core.transactions SET observation_time = observation_time - %s, "
        "ingested_at = ingested_at - %s WHERE transaction_id = %s",
        age, age, tx_id,
    )
    plane.sql(
        "UPDATE data_plane.canonical_lineage SET projected_at = projected_at - %s "
        "WHERE source_id = %s",
        age, source_id,
    )
    snapshot = plane.sql(
        "SELECT ctid::text, observation_time, ingested_at, net_amount "
        "FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    )
    lineage_before = plane.sql(
        "SELECT source_snapshot_id::text, content_sha256, projected_at "
        "FROM data_plane.canonical_lineage WHERE source_id = %s",
        source_id,
    )

    # Exact replay returns False and keeps both clocks and the stored tuple.
    replay_env = SourceEnvelope(
        source_kind=env1.source_kind,
        source_id=env1.source_id,
        source_document=dict(env1.source_document),
        source_updated_at=env1.source_updated_at,
        observed_at=t1 + timedelta(hours=2),
        source_snapshot_id=env1.source_snapshot_id,
        content_sha256=env1.content_sha256,
        run_id=run_id,
    )
    with plane.connect() as conn, conn.transaction():
        lookup = _PostgresLookup(conn)
        replay_proj = project_transaction(replay_env, lookup)
        replayed = plane.store._upsert_transaction(conn, replay_env, replay_proj)
    assert replayed is False
    assert plane.sql(
        "SELECT ctid::text, observation_time, ingested_at, net_amount "
        "FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    ) == snapshot
    assert plane.sql(
        "SELECT source_snapshot_id::text, content_sha256, projected_at "
        "FROM data_plane.canonical_lineage WHERE source_id = %s",
        source_id,
    ) == lineage_before

    # Same-source content update returns False (row already existed) and advances clocks.
    t2 = t1 + timedelta(hours=3)
    env2 = _order_envelope(run_id, source_id, amount=Decimal("150.00"), observed_at=t2)
    with plane.connect() as conn, conn.transaction():
        lookup = _PostgresLookup(conn)
        proj2 = project_transaction(env2, lookup)
        updated = plane.store._upsert_transaction(conn, env2, proj2)
        plane.store._record_lineage(
            conn, env2, proj2.tenant_id, "core.transactions", proj2.transaction_id
        )
    assert updated is False
    updated_row = plane.sql(
        "SELECT net_amount, observation_time, ingested_at "
        "FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    )
    assert updated_row == [(Decimal("150.00"), t2, t2)]
    assert plane.sql(
        "SELECT source_kind, authority_rank, source_snapshot_id::text "
        "FROM data_plane.transaction_authority WHERE transaction_id = %s",
        tx_id,
    ) == [("orders", 1, env2.source_snapshot_id)]
    lineage_after_update = plane.sql(
        "SELECT source_snapshot_id::text, content_sha256 "
        "FROM data_plane.canonical_lineage WHERE source_id = %s ORDER BY projected_at, source_snapshot_id",
        source_id,
    )

    # Lower-priority TRANSACTION (rank 2) is rejected without modifying row, clocks, or lineage.
    low_env = _order_envelope(
        run_id,
        source_id,
        amount=Decimal("50.00"),
        observed_at=t2 + timedelta(hours=1),
        source_kind=SourceKind.TRANSACTION,
    )
    with pytest.raises(SourceContractError) as exc_info:
        with plane.connect() as conn, conn.transaction():
            lookup = _PostgresLookup(conn)
            low_proj = project_transaction(low_env, lookup)
            plane.store._upsert_transaction(conn, low_env, low_proj)
    assert exc_info.value.reason_code is QuarantineReason.SOURCE_SUPERSEDED
    assert plane.sql(
        "SELECT net_amount, observation_time, ingested_at "
        "FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    ) == updated_row
    assert plane.sql(
        "SELECT source_kind, authority_rank, source_snapshot_id::text "
        "FROM data_plane.transaction_authority WHERE transaction_id = %s",
        tx_id,
    ) == [("orders", 1, env2.source_snapshot_id)]
    assert plane.sql(
        "SELECT source_snapshot_id::text, content_sha256 "
        "FROM data_plane.canonical_lineage WHERE source_id = %s ORDER BY projected_at, source_snapshot_id",
        source_id,
    ) == lineage_after_update

    # Authority upgrade: TRANSACTION (rank 2) inserts first -> ORDERS (rank 1) takes over -> TRANSACTION rejected.
    upgrade_id = "SIMULATED-insert-result-002"
    upgrade_tx = transaction_id_for_source(upgrade_id)
    tx_env = _order_envelope(
        run_id,
        upgrade_id,
        amount=Decimal("200.00"),
        observed_at=t1,
        source_kind=SourceKind.TRANSACTION,
    )
    with plane.connect() as conn, conn.transaction():
        lookup = _PostgresLookup(conn)
        tx_proj = project_transaction(tx_env, lookup)
        assert plane.store._upsert_transaction(conn, tx_env, tx_proj) is True
        plane.store._record_lineage(
            conn, tx_env, tx_proj.tenant_id, "core.transactions", tx_proj.transaction_id
        )
    assert plane.sql(
        "SELECT source_kind, authority_rank FROM data_plane.transaction_authority WHERE transaction_id = %s",
        upgrade_tx,
    ) == [("transaction", 2)]

    ord_env = _order_envelope(
        run_id,
        upgrade_id,
        amount=Decimal("220.00"),
        observed_at=t2,
        source_kind=SourceKind.ORDERS,
    )
    with plane.connect() as conn, conn.transaction():
        lookup = _PostgresLookup(conn)
        ord_proj = project_transaction(ord_env, lookup)
        assert plane.store._upsert_transaction(conn, ord_env, ord_proj) is False
        plane.store._record_lineage(
            conn, ord_env, ord_proj.tenant_id, "core.transactions", ord_proj.transaction_id
        )
    assert plane.sql(
        "SELECT net_amount, observation_time, ingested_at FROM core.transactions WHERE transaction_id = %s",
        upgrade_tx,
    ) == [(Decimal("220.00"), t2, t2)]
    assert plane.sql(
        "SELECT source_kind, authority_rank, source_snapshot_id::text "
        "FROM data_plane.transaction_authority WHERE transaction_id = %s",
        upgrade_tx,
    ) == [("orders", 1, ord_env.source_snapshot_id)]
    with pytest.raises(SourceContractError) as exc_info:
        with plane.connect() as conn, conn.transaction():
            lookup = _PostgresLookup(conn)
            plane.store._upsert_transaction(conn, tx_env, project_transaction(tx_env, lookup))
    assert exc_info.value.reason_code is QuarantineReason.SOURCE_SUPERSEDED

    # Existing apply_batch caller ignores the return value cleanly.
    batch_id = "SIMULATED-insert-result-003"
    batch_tx = transaction_id_for_source(batch_id)
    batch_env = _order_envelope(run_id, batch_id, amount=Decimal("300.00"), observed_at=t1)
    first_batch = plane.store.apply_batch(SourceKind.ORDERS, [batch_env], partition_key="p")
    assert first_batch.quarantine_reason_counts == {}
    assert len(first_batch.valid_snapshot_checksums) == 1
    plane.sql(
        "UPDATE core.transactions SET observation_time = observation_time - %s, "
        "ingested_at = ingested_at - %s WHERE transaction_id = %s",
        age, age, batch_tx,
    )
    batch_snapshot = plane.sql(
        "SELECT ctid::text, observation_time, ingested_at, net_amount "
        "FROM core.transactions WHERE transaction_id = %s",
        batch_tx,
    )
    batch_replay = SourceEnvelope(
        source_kind=batch_env.source_kind,
        source_id=batch_env.source_id,
        source_document=dict(batch_env.source_document),
        source_updated_at=batch_env.source_updated_at,
        observed_at=t2,
        source_snapshot_id=batch_env.source_snapshot_id,
        content_sha256=batch_env.content_sha256,
        run_id=run_id,
    )
    second_batch = plane.store.apply_batch(SourceKind.ORDERS, [batch_replay], partition_key="p")
    assert second_batch.quarantine_reason_counts == {}
    assert len(second_batch.valid_snapshot_checksums) == 1
    assert plane.sql(
        "SELECT ctid::text, observation_time, ingested_at, net_amount "
        "FROM core.transactions WHERE transaction_id = %s",
        batch_tx,
    ) == batch_snapshot


@pytest.mark.parametrize("race", ["committed-after-for-share", "uncommitted-before-for-share"])
def test_two_connection_concurrent_insert_of_missing_id_returns_false_and_rolls_back(
    plane: Plane, race: str
) -> None:
    run_id = str(uuid4())
    plane.store.begin_run(run_id, SourceKind.ORDERS, "SIMULATED", None, _at(1, 0))
    source_id = f"SIMULATED-race-{race}"
    tx_id = transaction_id_for_source(source_id)
    store_id = store_id_for_place(PLACE)
    assert plane.sql("SELECT 1 FROM core.transactions WHERE transaction_id = %s", tx_id) == []

    external_amount = Decimal("777.00")
    external_obs = datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC)
    external_ing = datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC)
    envelope = _order_envelope(run_id, source_id, amount=Decimal("100.00"), observed_at=_at(1, 4))
    observed: list[bool] = []

    if race == "committed-after-for-share":
        def inject_commit() -> None:
            with plane.connect() as ext_conn, ext_conn.transaction():
                _insert_external_transaction(
                    ext_conn,
                    tx_id,
                    store_id,
                    source_id,
                    amount=external_amount,
                    observation_time=external_obs,
                    ingested_at=external_ing,
                )

        with pytest.raises(_ConcurrentInsertRefused):
            _guarded_apply_new_order(
                plane, envelope, observed=observed, after_for_share=inject_commit
            )
    else:
        inserted_event = threading.Event()
        racer_error: list[BaseException] = []

        def run_racer() -> None:
            try:
                with plane.connect() as racer_conn, racer_conn.transaction():
                    _insert_external_transaction(
                        racer_conn,
                        tx_id,
                        store_id,
                        source_id,
                        amount=external_amount,
                        observation_time=external_obs,
                        ingested_at=external_ing,
                    )
                    inserted_event.set()
                    _wait_for_pg_lock_waiter(plane, timeout=10.0)
            except BaseException as exc:  # noqa: BLE001
                inserted_event.set()
                racer_error.append(exc)

        thread = threading.Thread(target=run_racer, name="concurrent-sql-inserter")
        thread.start()
        assert inserted_event.wait(timeout=5.0)
        try:
            with pytest.raises(_ConcurrentInsertRefused):
                _guarded_apply_new_order(plane, envelope, observed=observed)
        finally:
            thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert racer_error == []

    assert observed == [False]
    assert plane.sql(
        "SELECT source_transaction_id, gross_amount, net_amount, observation_time, "
        "ingested_at, source_system FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    ) == [
        (
            source_id,
            external_amount,
            external_amount,
            external_obs,
            external_ing,
            "external_sql_writer",
        )
    ]
    assert plane.sql(
        "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s", tx_id
    ) == []
    assert plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", source_id
    ) == []


def test_two_connection_uncommitted_racer_rollback_allows_first_insert(plane: Plane) -> None:
    run_id = str(uuid4())
    plane.store.begin_run(run_id, SourceKind.ORDERS, "SIMULATED", None, _at(1, 0))
    source_id = "SIMULATED-race-racer-rollback"
    tx_id = transaction_id_for_source(source_id)
    store_id = store_id_for_place(PLACE)
    observed_at = _at(1, 4)
    envelope = _order_envelope(run_id, source_id, amount=Decimal("125.00"), observed_at=observed_at)
    inserted_event = threading.Event()
    racer_error: list[BaseException] = []

    def run_racer() -> None:
        try:
            with (
                plane.connect() as racer_conn,
                racer_conn.transaction(force_rollback=True),
            ):
                _insert_external_transaction(
                    racer_conn,
                    tx_id,
                    store_id,
                    source_id,
                    amount=Decimal("888.00"),
                    observation_time=datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC),
                    ingested_at=datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC),
                )
                inserted_event.set()
                _wait_for_pg_lock_waiter(plane, timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            inserted_event.set()
            racer_error.append(exc)

    thread = threading.Thread(target=run_racer, name="concurrent-sql-inserter-rollback")
    thread.start()
    assert inserted_event.wait(timeout=5.0)
    observed: list[bool] = []
    try:
        result = _guarded_apply_new_order(plane, envelope, observed=observed)
    finally:
        thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert racer_error == []
    assert observed == [True]
    assert result.quarantine_reason_counts == {}
    assert len(result.valid_snapshot_checksums) == 1
    assert plane.sql(
        "SELECT source_transaction_id, net_amount, observation_time, ingested_at, source_system "
        "FROM core.transactions WHERE transaction_id = %s",
        tx_id,
    ) == [(source_id, Decimal("125.00"), observed_at, observed_at, "fongniao_prod")]
    assert plane.sql(
        "SELECT source_kind, authority_rank FROM data_plane.transaction_authority "
        "WHERE transaction_id = %s",
        tx_id,
    ) == [("orders", 1)]
    assert len(
        plane.sql(
            "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", source_id
        )
    ) == 1


def test_two_connection_different_id_normal_same_id_insert_and_caller_rollback(
    plane: Plane,
) -> None:
    run_id = str(uuid4())
    plane.store.begin_run(run_id, SourceKind.ORDERS, "SIMULATED", None, _at(1, 0))
    store_id = store_id_for_place(PLACE)
    observed_at = _at(1, 4)

    # Different ID: uncommitted insert on connection 2 does not block connection 1.
    other_source_id = "SIMULATED-diff-id-other"
    other_tx_id = transaction_id_for_source(other_source_id)
    other_obs = datetime(2026, 2, 2, 1, 2, 3, tzinfo=UTC)
    other_ing = datetime(2026, 2, 2, 4, 5, 6, tzinfo=UTC)
    source_id = "SIMULATED-diff-id-main"
    tx_id = transaction_id_for_source(source_id)
    assert other_tx_id != tx_id
    envelope = _order_envelope(run_id, source_id, amount=Decimal("210.00"), observed_at=observed_at)
    inserted_event = threading.Event()
    commit_event = threading.Event()
    racer_error: list[BaseException] = []

    def run_other_id() -> None:
        try:
            with plane.connect() as conn2, conn2.transaction():
                _insert_external_transaction(
                    conn2,
                    other_tx_id,
                    store_id,
                    other_source_id,
                    amount=Decimal("555.00"),
                    observation_time=other_obs,
                    ingested_at=other_ing,
                )
                inserted_event.set()
                assert commit_event.wait(timeout=10.0)
        except BaseException as exc:  # noqa: BLE001
            inserted_event.set()
            racer_error.append(exc)

    thread = threading.Thread(target=run_other_id, name="concurrent-different-id")
    thread.start()
    assert inserted_event.wait(timeout=5.0)
    diff_observed: list[bool] = []
    try:
        diff_result = _guarded_apply_new_order(plane, envelope, observed=diff_observed)
        assert diff_observed == [True]
        assert diff_result.quarantine_reason_counts == {}
    finally:
        commit_event.set()
        thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert racer_error == []

    assert plane.sql(
        "SELECT source_transaction_id, net_amount, observation_time, ingested_at, source_system "
        "FROM core.transactions WHERE transaction_id = ANY(%s::uuid[]) ORDER BY source_transaction_id",
        [tx_id, other_tx_id],
    ) == [
        (source_id, Decimal("210.00"), observed_at, observed_at, "fongniao_prod"),
        (other_source_id, Decimal("555.00"), other_obs, other_ing, "external_sql_writer"),
    ]
    assert plane.sql(
        "SELECT transaction_id FROM data_plane.transaction_authority "
        "WHERE transaction_id = ANY(%s::uuid[])",
        [tx_id, other_tx_id],
    ) == [(tx_id,)]
    assert plane.sql(
        "SELECT source_id FROM data_plane.canonical_lineage WHERE source_id = ANY(%s::text[])",
        [source_id, other_source_id],
    ) == [(source_id,)]

    # Caller transaction rollback leaves no row, authority, or lineage behind.
    rollback_source_id = "SIMULATED-caller-rollback"
    rollback_tx_id = transaction_id_for_source(rollback_source_id)
    rollback_env = _order_envelope(
        run_id, rollback_source_id, amount=Decimal("340.00"), observed_at=observed_at
    )
    rb_observed: list[bool] = []
    with pytest.raises(_CallerRollbackSentinel):
        _guarded_apply_new_order(
            plane, rollback_env, observed=rb_observed, rollback_after_upsert=True
        )
    assert rb_observed == [True]
    assert plane.sql(
        "SELECT 1 FROM core.transactions WHERE transaction_id = %s", rollback_tx_id
    ) == []
    assert plane.sql(
        "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s", rollback_tx_id
    ) == []
    assert plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", rollback_source_id
    ) == []

    # Normal same-ID insert immediately after rollback succeeds and returns True.
    retry_observed: list[bool] = []
    retry_result = _guarded_apply_new_order(plane, rollback_env, observed=retry_observed)
    assert retry_observed == [True]
    assert retry_result.quarantine_reason_counts == {}
    assert len(retry_result.valid_snapshot_checksums) == 1
    assert plane.sql(
        "SELECT source_transaction_id, net_amount, observation_time, ingested_at, source_system "
        "FROM core.transactions WHERE transaction_id = %s",
        rollback_tx_id,
    ) == [(rollback_source_id, Decimal("340.00"), observed_at, observed_at, "fongniao_prod")]
    assert plane.sql(
        "SELECT source_kind, authority_rank FROM data_plane.transaction_authority "
        "WHERE transaction_id = %s",
        rollback_tx_id,
    ) == [("orders", 1)]
    assert len(
        plane.sql(
            "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s",
            rollback_source_id,
        )
    ) == 1
