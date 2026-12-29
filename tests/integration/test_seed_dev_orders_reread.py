"""Restore and reread SIMULATED orders through the real CLI, store and views.

Runs against the tree the workflow builds: this branch overlaid with dev code
(see "Use dev data-platform code" in seed-dev-orders-reread.yml) plus dev's
tests/conftest.py and tests/integration/test_order_run_settlement.py, whose
simulated plane is reused. An isolated PostgreSQL holds the real schema and
views; a small in-memory collection stands in for the sample Mongo.
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import json
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from apps.data_platform.contracts import BackfillWindow, SourceKind
from apps.data_platform.source import MongoSource
from product_ops.data_platform import backfill
from tests.integration import test_order_run_settlement as settlement
from tests.integration.test_order_run_settlement import (
    FAILED,
    LEGACY,
    _at,
    _failed_reconciliation,
    _running,
    _window,
)

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / ".github/scripts/seed_dev_orders_reread_driver.py"
WORKFLOW = ROOT / ".github/workflows/seed-dev-orders-reread.yml"
PLACE = "ODP-DEMO-SITESCORE-001-STORE-001"
SECRET = "SIMULATED p@ss"
RAW_DB_URL = "postgresql://simulated:SIMULATED%20p%40ss@10.0.0.9/oday"
APPROVAL = {
    "SETTLEMENT_APPROVED_BY": "approver",
    "SETTLEMENT_APPROVED_AT": "2026-01-01T10:00:00+08:00",
    "SETTLEMENT_REASON": "SIMULATED: this run can never succeed",
    "SETTLEMENT_EVIDENCE": "https://example.invalid/approvals/1",
    "SETTLEMENT_RECORDED_BY": "operator",
}


class _Session:
    def __init__(self, orders: _Orders) -> None:
        self.orders = orders

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def with_transaction(self, callback: Any) -> None:
        before = dict(self.orders.documents)
        try:
            callback(self)
        except BaseException:
            self.orders.documents = before
            raise


class _Orders(settlement._Orders):
    """Adds what the restore and the row count use."""

    def find(self, query: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if "_id" not in query:
            return super().find(query, *args, **kwargs)
        self._rows = [dict(self.documents[key]) for key in query["_id"]["$in"] if key in self.documents]
        return self

    def count_documents(self, query: dict[str, Any]) -> int:
        return len(list(self.find(query)))

    def insert_many(self, documents: list[dict[str, Any]], *, ordered: bool, session: Any) -> None:
        for document in documents:
            if document["_id"] in self.documents:
                raise RuntimeError(f"duplicate key {document['_id']}")
            self.documents[document["_id"]] = dict(document)


class _Database(dict):
    @property
    def client(self) -> Any:
        return self

    def start_session(self) -> _Session:
        return _Session(self["orders"])


class _RawLoader(settlement._RawLoader):
    """Keeps the stored document, and can fail in the middle of a run."""

    failure: BaseException | None = None

    def load(self, source_kind: Any, envelopes: Any) -> Any:
        if self.failure is not None:
            raise self.failure
        result = super().load(source_kind, envelopes)
        with self._connect() as connection:
            for envelope in envelopes:
                connection.execute(
                    "UPDATE fongniao_raw.raw_orders SET source_document = %s::jsonb "
                    "WHERE source_snapshot_id = %s",
                    (json.dumps(envelope.source_document), envelope.source_snapshot_id),
                )
        return result


@pytest.fixture
def driver(monkeypatch) -> Any:
    spec = importlib.util.spec_from_file_location("seed_dev_orders_reread_driver", DRIVER)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    for name in (*APPROVAL, "CONFIRM", "FROM_STEP", "TO_STEP", "RECOVER_RUN_ID", "OPERATION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAW_DB_URL", RAW_DB_URL)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/simulated")
    handlers = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)}
    yield module
    for name, handler in handlers.items():
        signal.signal(name, handler)


class Dev:
    """A small dev: two legacy runs, one projected failure and a four-step plan."""

    def __init__(self, driver: Any, database: Any, monkeypatch: Any, evidence: Path) -> None:
        monkeypatch.setattr(settlement, "MERCHANT", driver.MERCHANT)
        monkeypatch.setattr(settlement, "PLACE", PLACE)
        monkeypatch.setattr(settlement, "_Orders", _Orders)
        monkeypatch.setattr(settlement, "_RawLoader", _RawLoader)
        monkeypatch.setattr(settlement, "CORE_SCHEMA", settlement.CORE_SCHEMA + (
            "ALTER TABLE fongniao_raw.raw_orders ADD COLUMN source_document JSONB;"
        ))
        self.driver, self.monkeypatch, self.evidence = driver, monkeypatch, evidence
        self.plane = plane = settlement.Plane(database, monkeypatch)
        self.source = MongoSource(plane.config, database=_Database(orders=plane.orders))
        self.active: dict[str, list[dict[str, Any]]] = {}
        self.tags: list[str] = []
        self.ids = [self._order(offset) for offset in range(12)]
        self.first = plane.historical_run(_window(0, 3), days_ago=12, **LEGACY)
        self.failed = plane.historical_run(_window(4, 8), days_ago=10, limit=3, **FAILED)
        self.last = plane.historical_run(_window(8, 11), days_ago=9, **LEGACY)
        self.deleted = self.ids[5:7]
        for name, value in {
            "PROJECTED_RUN": self.failed, "PROJECTED_RECORDS": 3, "STRANDED_RUNS": (self.failed,),
            "EVIDENCE_DIR": evidence, "_configure": lambda: None, "_connect": plane.connect,
            "_source": lambda: self.source, "_github": self.github,
        }.items():
            monkeypatch.setattr(driver, name, value)

        def step(number: int, kind: str, first: int, end: int, settles: str) -> dict[str, Any]:
            return {"step": number, "kind": kind, "start": str(_at(first).date()),
                    "end": str(_at(end).date()), "settles": [settles]}

        self.publish("reread-plan.json", {
            "steps": [
                step(1, "reread", 0, 4, "2026-01-01__2026-01-04"),
                step(2, "approved_settlement", 4, 8, self.failed),
                step(3, "reread", 8, 12, "2026-01-09__2026-01-12"),
            ],
            "day_proofs": [{"kind": "daily_proof", "start": "2026-01-09T16:00:00Z",
                            "end": "2026-01-11T16:00:00Z"}],
        })
        self.publish("d665-orders-missing-from-source.json",
                     {"run_id": self.failed, "source_ids": self.deleted})

    def _order(self, offset: int, number: int = 1) -> str:
        order = f"{PLACE}-ORD-{_at(offset):%Y%m%d}-{number}"
        self.plane.orders.documents[order] = {
            "_id": order, "id": order, "orderId": order, "merchant": {"_id": self.driver.MERCHANT},
            "place": {"_id": PLACE}, "state": "TRADE_SUCCESS", "amount": 100.0 + offset / 4,
            "currency": "TWD", "payment": {"payGateway": "linepay", "currency": "TWD"},
            "createdAt": _at(offset, 2), "updatedAt": _at(offset, 3),
        }
        return order

    def publish(self, name: str, document: dict[str, Any]) -> None:
        payload = json.dumps(document).encode()
        (self.evidence / name).write_bytes(payload)
        self.monkeypatch.setitem(self.driver.PINNED, name, hashlib.sha256(payload).hexdigest())

    def github(self, path: str) -> Any:
        if path.startswith("git/"):
            return [{"ref": f"refs/tags/{tag}"} for tag in self.tags]
        return {"workflow_runs": self.active.get(path.split("/")[2], [])}

    def delete_source(self) -> None:
        for order in self.deleted:
            del self.plane.orders.documents[order]

    def runs(self) -> list[tuple[Any, ...]]:
        return self.plane.sql(
            "SELECT run_id::text, status FROM data_plane.ingestion_runs ORDER BY started_at"
        )

    def operate(self, operation: str, capsys: Any, scope: str = "", **inputs: str) -> tuple[int, str]:
        first, _, last = scope.partition("-")
        confirm = f"WRITE-DEV-SIMULATED-ORDERS {operation} {scope}".strip()
        values = APPROVAL | {"CONFIRM": confirm, "FROM_STEP": first, "TO_STEP": last} | inputs
        return invoke(self.driver, self.monkeypatch, capsys, operation, values)


def invoke(
    driver: Any, monkeypatch: Any, capsys: Any, operation: str, values: dict[str, str]
) -> tuple[int, str]:
    capsys.readouterr()
    with monkeypatch.context() as patch:
        for name, value in ({"OPERATION": operation, "RECOVER_RUN_ID": ""} | values).items():
            patch.setenv(name, value)
        patch.setattr(sys, "stdout", sys.stdout)
        patch.setattr(sys, "stderr", sys.stderr)
        code = driver.main()
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.fixture
def dev(driver, intake_blank_db, monkeypatch, tmp_path) -> Dev:
    return Dev(driver, intake_blank_db, monkeypatch, tmp_path)


# ------------------------------------------------------------------------ restore


def test_restore_inserts_exactly_the_deleted_orders_once(dev: Dev, capsys) -> None:
    complete = dict(dev.plane.orders.documents)
    dev.delete_source()
    remaining = dict(dev.plane.orders.documents)
    code, output = dev.operate("check", capsys)
    assert code == 0 and "source orders to restore" in output
    assert dev.plane.orders.documents == remaining

    before = dev.runs(), dev.plane.clocks(), dev.plane.lineage()
    code, output = dev.operate("restore", capsys)
    assert code == 0, output
    assert "restored 2 orders and read them back" in output
    approval = json.loads(output.split("APPROVAL ", 1)[1].splitlines()[0])
    assert approval == {"confirm": "WRITE-DEV-SIMULATED-ORDERS restore"} | {
        name.removeprefix("SETTLEMENT_").lower(): value for name, value in APPROVAL.items()
    }
    assert dev.plane.orders.documents == complete
    assert isinstance(dev.plane.orders.documents[dev.deleted[0]]["createdAt"], datetime)
    assert (dev.runs(), dev.plane.clocks(), dev.plane.lineage()) == before
    for part in ("unsettled", "original_runs", "order_clocks", "approvals"):
        assert f"SECTION6 before restore {part}" in output
        assert f"SECTION6 after restore {part}" in output

    code, output = dev.operate("restore", capsys)
    assert code == 0 and "already restored; nothing written" in output
    assert dev.plane.orders.documents == complete


def test_restore_writes_nothing_when_any_precondition_differs(dev: Dev, capsys) -> None:
    dev.delete_source()
    remaining = dict(dev.plane.orders.documents)

    def refused(message: str) -> None:
        code, output = dev.operate("restore", capsys)
        assert code == 1 and message in output, output
        assert dev.plane.orders.documents == remaining

    # One more order of the run is gone than was reviewed, then one fewer.
    extra = remaining.pop(dev.ids[4])
    del dev.plane.orders.documents[dev.ids[4]]
    refused("not the reviewed list: 3 missing")
    remaining[dev.ids[4]] = dev.plane.orders.documents[dev.ids[4]] = extra
    dev.publish("d665-orders-missing-from-source.json",
                {"run_id": dev.failed, "source_ids": [*dev.deleted, dev.ids[9]]})
    refused("not the reviewed list: 2 missing")
    dev.publish("d665-orders-missing-from-source.json",
                {"run_id": dev.failed, "source_ids": dev.deleted})
    (dev.evidence / "d665-orders-missing-from-source.json").write_text("{}")
    refused("not the reviewed version")
    dev.publish("d665-orders-missing-from-source.json",
                {"run_id": dev.failed, "source_ids": dev.deleted})

    # One of the two stored documents no longer reproduces its content hash.
    change = (
        "UPDATE fongniao_raw.raw_orders SET source_document = "
        "jsonb_set(source_document, %s::text[], %s::jsonb) WHERE source_document->>'_id' = %s"
    )
    dev.plane.sql(change, ["amount"], "1", dev.deleted[1])
    refused("does not reproduce its recorded content_sha256")
    dev.plane.sql(change, ["merchant", "_id"], '"ODP-DEMO-FONGNIAO-001"', dev.deleted[1])
    refused("does not belong to the simulated merchant")
    # An order still present in the source has other content than the run read.
    kept = dev.plane.orders.documents[dev.ids[4]]
    remaining[dev.ids[4]] = dev.plane.orders.documents[dev.ids[4]] = kept | {"amount": 1.0}
    dev.plane.sql(change, ["merchant", "_id"], json.dumps(dev.driver.MERCHANT), dev.deleted[1])
    dev.plane.sql(change, ["amount"], "101.5", dev.deleted[1])
    refused("source orders differ from the run")


# ------------------------------------------------------------------------- reread


def test_plan_runs_in_order_resumes_and_skips_completed_steps(dev: Dev, capsys) -> None:
    plane = dev.plane
    original, clocks = plane.runs(dev.failed), plane.clocks()
    assert plane.unsettled() == {dev.first, dev.failed, dev.last}
    code, output = dev.operate("reread", capsys, "2-3")
    assert code == 1 and "start at step 1" in output

    dev.delete_source()
    code, output = dev.operate("reread", capsys, "1-3")
    assert code == 1 and "restore the deleted source orders first" in output
    assert plane.unsettled() == {dev.failed, dev.last}  # step 1 done, step 2 never started
    assert dev.operate("restore", capsys)[0] == 0

    code, output = dev.operate("reread", capsys, "1-2")
    assert code == 0, output
    assert 'SKIP step 1 {"reason": "already complete"}' in output
    assert "START step 1" not in output and "DONE step 2" in output
    assert plane.unsettled() == {dev.last}
    assert plane.approvals() == [(dev.failed,)]

    code, output = dev.operate("reread", capsys, "3-4")
    assert code == 0, output
    assert output.index("DONE step 3") < output.index("START step 4")
    assert "GEOGRAPHIC DAYS" in output
    assert plane.unsettled() == set()
    # Taipei business days, never the UTC day windows that share a legacy label.
    assert plane.sql(
        "SELECT partition_key, window_start FROM data_plane.ingestion_runs "
        "WHERE partition_key LIKE '%%@%%' ORDER BY 1", *(),
    ) == [(f"2026-01-{day}@Asia/Taipei", datetime(2026, 1, day - 1, 16, tzinfo=UTC))
          for day in (10, 11)]
    assert plane.runs(dev.failed) == original
    assert {key: value for key, value in plane.clocks().items() if key in clocks} == clocks

    finished = dev.runs()
    code, output = dev.operate("reread", capsys, "1-4")
    assert code == 0 and "START" not in output
    assert dev.runs() == finished
    code, output = dev.operate("check", capsys)
    assert code == 0 and '"complete": [1, 2, 3, 4], "next_step": null' in output


@pytest.mark.parametrize(
    ("failure", "result"),
    [(ConnectionError(f"lost {RAW_DB_URL} for {SECRET}"), "RESULT: FAILED"),
     (KeyboardInterrupt(), "RESULT: CANCELLED")],
    ids=["error", "cancelled"],
)
def test_a_failed_step_stops_the_plan_and_can_be_resumed(dev: Dev, capsys, failure, result) -> None:
    loader = dev.plane.runner._raw_loader
    assert dev.operate("reread", capsys, "1-1")[0] == 0
    loader.failure = failure
    code, output = dev.operate("reread", capsys, "2-4")
    assert code == 1 and result in output
    assert "START step 3" not in output
    assert SECRET not in output and "SIMULATED%20p" not in output and "10.0.0.9" not in output
    assert dev.runs()[-1][1] == "FAILED"
    assert dev.plane.approvals() == []

    loader.failure = None
    code, output = dev.operate("reread", capsys, "2-4")
    assert code == 0, output
    assert dev.plane.unsettled() == set()


@contextmanager
def _runner_lost(dev: Dev, *, load: int = 1) -> Iterator[None]:
    """The runner vanishes in the given load: nothing can mark its run as failed."""
    loader, calls = dev.plane.runner._raw_loader, itertools.count(1)
    real = loader.load

    def vanishing(*args: Any) -> Any:
        if next(calls) == load:
            raise ConnectionError("runner lost")
        return real(*args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.plane.store, "fail_run", lambda *_args, **_kwargs: None)
        patch.setattr(loader, "load", vanishing)
        yield


def _age(dev: Dev, run: str) -> None:
    dev.plane.sql(
        "UPDATE data_plane.ingestion_runs SET started_at = started_at - interval '25 hours' "
        "WHERE run_id = %s", run,
    )


def _killed(dev: Dev, start: datetime, end: datetime) -> str:
    """A reread of one window whose runner vanished, more than a day ago."""
    known = {run for run, _ in dev.runs()}
    with _runner_lost(dev), pytest.raises(ConnectionError):
        backfill.main([
            "--kind", "orders", "--no-resume", "--start", start.isoformat(), "--end", end.isoformat(),
            "--partition-days", str((end - start).days), "--max-partitions", "1",
        ])
    [run] = {run for run, _ in dev.runs()} - known
    return run


def _hint(output: str) -> str:
    """The complete RECOVER_RUN_ID the tool printed, used exactly as it is."""
    return output.split("set RECOVER_RUN_ID to ", 1)[1].splitlines()[0].rstrip(")")


def _follow_the_hints(dev: Dev, capsys: Any, scope: str) -> list[str]:
    """Do what the tool prints until the step is done; return the runs it named."""
    named: list[str] = []
    while True:
        code, output = dev.operate("reread", capsys, scope)
        if code == 0:
            assert "RESULT: OK" in output
            return named
        hint = _hint(output)
        assert not set(hint.split(",")) & set(named), output
        named += hint.split(",")
        code, output = dev.operate("reread", capsys, scope, RECOVER_RUN_ID=hint)
        assert code == 0, output


@pytest.mark.parametrize(("step", "window"), [(1, (0, 4)), (2, (4, 8))], ids=["plain", "approved"])
def test_a_killed_reread_needs_an_approved_recovery(dev: Dev, capsys, step, window) -> None:
    if step == 2:
        assert dev.operate("reread", capsys, "1-1")[0] == 0
    killed = _killed(dev, *map(_at, window))
    scope = f"{step}-{step}"
    code, output = dev.operate("reread", capsys, scope)
    assert code == 1 and "started in the last 24 hours" in output
    _age(dev, killed)
    code, output = dev.operate("reread", capsys, scope)
    assert code == 1 and f"set RECOVER_RUN_ID to {killed}" in output
    code, output = dev.operate("reread", capsys, scope, RECOVER_RUN_ID=dev.last)
    assert code == 1 and "not an unsettled cut-off reread of this step" in output

    code, output = dev.operate("reread", capsys, scope, RECOVER_RUN_ID=killed)
    assert code == 0, output
    assert killed not in dev.plane.unsettled()
    assert {row[0] for row in dev.plane.approvals()} == {killed} | ({dev.failed} if step == 2 else set())
    code, output = dev.operate("reread", capsys, f"{step}-4")
    assert code == 0 and f"SKIP step {step}" in output
    assert dev.plane.unsettled() == set()


@pytest.mark.parametrize("load", [1, 2], ids=["cut-off-run", "own-run"])
def test_a_recovery_that_is_killed_itself_can_be_recovered(dev: Dev, capsys, load) -> None:
    """An approved step recovers with two rereads; the runner vanishes in either."""
    assert dev.operate("reread", capsys, "1-1")[0] == 0
    first = _killed(dev, _at(4), _at(8))
    _age(dev, first)
    known = {run for run, _ in dev.runs()}
    with _runner_lost(dev, load=load):
        code, output = dev.operate("reread", capsys, "2-2", RECOVER_RUN_ID=first)
    assert code == 1 and "step 2 recovery failed; no later step was started" in output
    [second] = {run for run, status in dev.runs() if status == "RUNNING"} - known
    _age(dev, second)

    assert set(_follow_the_hints(dev, capsys, "2-2")) == {first, second}
    assert dev.plane.unsettled() == {dev.last}
    code, output = dev.operate("reread", capsys, "2-4")
    assert code == 0 and "SKIP step 2" in output, output
    assert dev.plane.unsettled() == set()


def test_a_recovery_that_pauses_halfway_continues_with_the_same_recover_run_id(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-1")[0] == 0
    killed = _killed(dev, _at(4), _at(8))
    _age(dev, killed)
    pauses = iter([None, "the daily feed is waiting"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.driver, "pause_before", lambda *_args: next(pauses))
        code, output = dev.operate("reread", capsys, "2-2", RECOVER_RUN_ID=killed)
    assert code == 0 and "PAUSED next_step=2" in output
    assert _hint(output) == killed
    assert dev.plane.unsettled() == {dev.failed, dev.last}
    # The second reread lists the cut-off run again, so it has to be named again.
    halfway = dev.runs()
    code, output = dev.operate("reread", capsys, "2-2")
    assert code == 1 and _hint(output) == killed, output
    assert dev.runs() == halfway
    code, output = dev.operate("reread", capsys, "2-2", RECOVER_RUN_ID=killed)
    assert code == 0 and "RESULT: OK" in output, output
    assert dev.plane.unsettled() == {dev.last}


def test_a_plain_step_killed_twice_can_be_recovered(dev: Dev, capsys) -> None:
    killed = [_killed(dev, _at(0), _at(4)) for _ in range(2)]
    for run in killed:
        _age(dev, run)
    assert set(_follow_the_hints(dev, capsys, "1-1")) == set(killed)
    code, output = dev.operate("reread", capsys, "1-4")
    assert code == 0 and "SKIP step 1" in output, output
    assert dev.plane.unsettled() == set()


PROOF_DAYS = [(_at(8, 16), _at(9, 16)), (_at(9, 16), _at(10, 16))]
STATES = ("RUNNING", "FAILED", "RECONCILIATION_FAILED")


def _cut_off_day(dev: Dev, *states: str, day: int = 0) -> list[str]:
    """Rereads of one proof day that each found a new order and ended in these states."""
    cut = []
    for state in states:
        cut.append(_cut_off(dev, state, PROOF_DAYS[day], late=9 + day))
        if state == "RUNNING":
            _age(dev, cut[-1])
    return cut


def _one_reread_of_the_day(dev: Dev, before: list[tuple[Any, ...]], cut: list[str], day: int = 0) -> None:
    """Exactly one new run: a complete read of this day alone, which settled every listed run."""
    known = [run for run, _ in before]
    [(reread, *rest)] = dev.plane.sql(
        "SELECT run_id::text, window_start, window_end, partition_key, status, reconciled, "
        "partition_complete, resumed_from FROM data_plane.ingestion_runs "
        "WHERE NOT run_id = ANY(%s::uuid[]) AND window_start = %s", known, PROOF_DAYS[day][0],
    )
    label = f"2026-01-{10 + day}@Asia/Taipei"
    assert rest == [*PROOF_DAYS[day], label, "SUCCEEDED", True, True, None]
    assert sorted(dev.plane.sql(
        "SELECT run_id::text FROM model_ready.order_run_settlement_approvals "
        "WHERE completion_run_id = %s", reread,
    )) == sorted((run,) for run in cut)
    assert dev.plane.sql(
        "SELECT count(*) FROM model_ready.order_run_settlements WHERE eof_run_id = %s "
        "AND run_id = ANY(%s::uuid[])", reread, [*cut, reread],
    ) == [(len(cut) + 1,)]


def _recover_the_day(dev: Dev, capsys: Any, cut: list[str]) -> None:
    """Follow the hint once: one reread settles the whole list and changes nothing else."""
    _refused_without_a_write(dev, capsys, "4-4", cut, dev.failed)
    before, kept, clocks = dev.runs(), dev.plane.runs(dev.failed, *cut), dev.plane.clocks()
    recorded = dev.plane.approvals()
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 1 and dev.runs() == before
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=_hint(output))
    assert code == 0 and output.count("START step 4") == 1, output
    assert len(dev.runs()) == len(before) + 1
    _one_reread_of_the_day(dev, before, cut)
    assert sorted(dev.plane.approvals()) == sorted([*recorded, *((run,) for run in cut)])
    assert dev.plane.unsettled() == set()
    assert dev.plane.runs(dev.failed, *cut) == kept
    assert {key: value for key, value in dev.plane.clocks().items() if key in clocks} == clocks


@pytest.mark.parametrize(
    "states",
    [*itertools.product(STATES, repeat=2), STATES, (*reversed(STATES), "RECONCILIATION_FAILED")],
    ids="+".join,
)
def test_a_proof_day_cut_off_several_times_takes_one_reread_of_that_day(dev: Dev, capsys, states) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    _recover_the_day(dev, capsys, _cut_off_day(dev, *states))
    code, output = dev.operate("reread", capsys, "4-4")  # the other day
    assert code == 0 and "RESULT: OK" in output, output
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 0 and "SKIP step 4" in output


@pytest.mark.parametrize("state", STATES)
def test_a_settled_proof_day_that_is_cut_off_again_lists_every_run_again(dev: Dev, capsys, state) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    _recover_the_day(dev, capsys, cut)
    again = _cut_off_day(dev, state)
    # An approval only holds for its own reread, so the new run reopens the day.
    assert {*cut, *again} <= dev.plane.unsettled()
    _recover_the_day(dev, capsys, [*cut, *again])


@pytest.mark.parametrize("state", STATES)
def test_a_proof_day_recovery_that_is_cut_off_itself_can_be_recovered(dev: Dev, capsys, state) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "RUNNING", "RECONCILIATION_FAILED")
    known, recorded = {run for run, _ in dev.runs()}, dev.plane.approvals()
    dev._order(9, number=99)  # an interrupted reread that found nothing new needs no approval
    with _reread_ends(dev, state):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "failed; no later step was started" in output, output
    assert dev.plane.approvals() == recorded
    [again] = {run for run, _ in dev.runs()} - known
    if state == "RUNNING":
        _age(dev, again)
    _recover_the_day(dev, capsys, [*cut, again])


def test_two_proof_days_cut_off_twice_take_one_reread_each(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    first = _cut_off_day(dev, "RUNNING", "RECONCILIATION_FAILED")
    second = _cut_off_day(dev, "RECONCILIATION_FAILED", "FAILED", day=1)
    _refused_without_a_write(dev, capsys, "4-4", [*first, *second], dev.failed)
    before = dev.runs()
    for one_day in (first, second):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(one_day))
        assert code == 1 and set(_hint(output).split(",")) == {*first, *second}, output
    assert dev.runs() == before
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=_hint(output))
    assert code == 0 and "RESULT: OK" in output, output
    assert len(dev.runs()) == len(before) + 2
    _one_reread_of_the_day(dev, before, first)
    _one_reread_of_the_day(dev, before, second, day=1)
    assert dev.plane.unsettled() == set()


def test_a_recovery_that_pauses_between_two_proof_days_continues(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    first = _cut_off_day(dev, "RUNNING", "FAILED")
    second = _cut_off_day(dev, "FAILED", "RUNNING", day=1)
    before, pauses = dev.runs(), iter([None, "the daily feed is waiting"])
    estimates: list[float] = []

    def pause(estimate: float, _started: float) -> str | None:
        estimates.append(estimate)
        return next(pauses)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.driver, "pause_before", pause)
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join([*first, *second]))
    assert code == 0 and "PAUSED next_step=4" in output, output
    # Each order is projected once inside the guarded canonical transaction.
    assert estimates == [
        dev.source.count(SourceKind.ORDERS, BackfillWindow(*day, "count")) * dev.driver.SECONDS_PER_ROW
        + dev.driver.STEP_OVERHEAD_SECONDS for day in PROOF_DAYS
    ]
    _one_reread_of_the_day(dev, before, first)
    # The first day is done, so its runs may not be named again.
    halfway = dev.runs()
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join([*first, *second]))
    assert code == 1 and sorted(_hint(output).split(",")) == sorted(second), output
    assert dev.runs() == halfway
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=_hint(output))
    assert code == 0 and "RESULT: OK" in output, output
    _one_reread_of_the_day(dev, halfway, second, day=1)
    assert len(dev.runs()) == len(before) + 2 and dev.plane.unsettled() == set()


def test_a_proof_day_with_a_recent_running_reread_waits(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = [*_cut_off_day(dev, "FAILED"), _cut_off(dev, "RUNNING", PROOF_DAYS[0], late=9)]
    before, clocks = dev.runs(), dev.plane.clocks()
    for named in ("", ",".join(cut)):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=named)
        assert code == 1 and "started in the last 24 hours" in output and "START" not in output, output
    assert dev.runs() == before and dev.plane.clocks() == clocks and dev.plane.approvals() == [(dev.failed,)]
    _age(dev, cut[1])
    _recover_the_day(dev, capsys, cut)


@pytest.mark.parametrize(
    "problem", ["deleted", "changed", "changed-earlier-order", "quarantined", "not-reproduced"]
)
def test_a_proof_day_whose_runs_are_not_reproduced_stays_unsettled(dev: Dev, capsys, problem) -> None:
    """All listed runs are settled or none, and the refusal moves no order clock."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    documents = dev.plane.orders.documents
    [(order,)] = dev.plane.sql(
        "SELECT source_id FROM data_plane.canonical_lineage WHERE run_id = %s", cut[0]
    )
    if problem == "changed-earlier-order":
        order = dev.ids[9]  # loaded by step 3, so no listed run projected it
    kept = documents[order]
    checksum = "UPDATE data_plane.ingestion_runs SET source_checksum = %s WHERE run_id = %s"
    [(recorded,)] = dev.plane.sql(
        "SELECT source_checksum FROM data_plane.ingestion_runs WHERE run_id = %s", cut[1]
    )
    if problem == "deleted":
        del documents[order]
    elif problem.startswith("changed"):
        documents[order] = kept | {"amount": 1.0}
    elif problem == "quarantined":
        dev.plane.sql(
            "INSERT INTO data_plane.quarantined_records (source_snapshot_id, source_kind, source_id, "
            "content_sha256, run_id, partition_key, reason_code, reason_detail) VALUES "
            "(gen_random_uuid(), 'orders', 'order-x', 'x', %s, 'k', 'INVALID_AMOUNT', 'SIMULATED')", cut[0],
        )
    else:
        dev.plane.sql(checksum, "f" * 64, cut[1])

    before, clocks, approvals = dev.runs(), dev.plane.clocks(), dev.plane.approvals()
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    if problem.startswith("changed"):  # projecting it would advance its clock
        assert code == 1 and "this read would change 1 stored orders" in output, output
        assert order in output and "SETTLEMENT_REFUSED" not in output
        assert dev.runs()[-1][1] == "FAILED"
    else:
        assert code == 1 and "SETTLEMENT_REFUSED" in output, output
    assert "failed; no later step was started" in output
    assert len(dev.runs()) == len(before) + 1
    assert dev.plane.approvals() == approvals and set(cut) <= dev.plane.unsettled()
    assert dev.plane.clocks() == clocks

    # Once the content is back, the same list is settled by one more reread.
    documents[order] = kept
    dev.plane.sql("DELETE FROM data_plane.quarantined_records WHERE run_id = %s", cut[0])
    dev.plane.sql(checksum, recorded, cut[1])
    _recover_the_day(dev, capsys, cut)


@contextmanager
def _source_changes(dev: Dev, moment: str, change: Any) -> Iterator[list[str]]:
    """Change the source once at this moment of the recovery; yields the loads made."""
    owner, name = {
        "before-the-cli": (backfill, "main"),  # every check of the tool itself is done
        "before-the-read": (dev.plane.store, "begin_run"),
        "after-the-read": (dev.plane.runner._raw_loader, "load"),
    }[moment]
    loads: list[str] = []
    pending = [change]
    with pytest.MonkeyPatch.context() as patch:
        load = dev.plane.runner._raw_loader.load

        def counted(kind: Any, envelopes: Any) -> Any:
            loads.extend(envelope.source_id for envelope in envelopes)
            return load(kind, envelopes)

        patch.setattr(dev.plane.runner._raw_loader, "load", counted)
        real = getattr(owner, name)

        def changing(*args: Any, **kwargs: Any) -> Any:
            if pending:
                pending.pop()()
            return real(*args, **kwargs)

        patch.setattr(owner, name, changing)
        # One order a batch: judging batch by batch would project the first ones.
        patch.setattr(dev.plane.runner, "_config", replace(dev.plane.config, batch_size=1))
        yield loads
    assert not pending


def _stored(dev: Dev, runs: list[str]) -> list[Any]:
    """Every row a refused recovery must leave as it was."""
    return [dev.plane.runs(dev.failed, *runs)] + [
        dev.plane.sql(f"SELECT to_jsonb(stored)::text FROM {table} AS stored ORDER BY 1")
        for table in (
            "core.transactions", "fongniao_raw.raw_orders", "data_plane.canonical_lineage",
            "data_plane.transaction_authority", "data_plane.quarantined_records",
            "model_ready.order_run_settlement_approvals",
        )
    ]


@pytest.mark.parametrize("moment", ["before-the-cli", "before-the-read"])
@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_an_order_that_changes_after_the_checks_is_refused_before_any_load(
    dev: Dev, capsys, order, moment
) -> None:
    """The judged content is the content the pipeline would project, not an earlier scan."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "RUNNING", "FAILED", "RECONCILIATION_FAILED")
    documents = dev.plane.orders.documents
    [(projected,)] = dev.plane.sql(
        "SELECT source_id FROM data_plane.canonical_lineage WHERE run_id = %s", cut[-1]
    )
    changed = projected if order == "projected-by-a-cut-off-run" else dev.ids[9]
    kept = documents[changed]
    dev._order(9, number=0)  # new and sorted first, so a batch precedes the changed order

    before, unchanged = dev.runs(), _stored(dev, cut)
    with _source_changes(dev, moment, lambda: documents.update({changed: kept | {"amount": 1.0}})) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "START step 4 recovery" in output, output
    assert _stored(dev, cut) == unchanged, output[output.index("SECTION6 diff"):]
    assert f"this read would change 1 stored orders, nothing loaded: ['{changed}']" in output
    assert '"order_clocks_changed": {"count": 0' in output and "JUDGED" not in output
    assert loads == []
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    documents[changed] = kept
    _recover_the_day(dev, capsys, cut)


STORED_ORDER = "(SELECT transaction_id FROM core.transactions WHERE source_transaction_id = %s)"


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE core.transactions SET net_amount = net_amount + 1 WHERE transaction_id = ",
        "UPDATE core.transactions SET transaction_status = 'voided' WHERE transaction_id = ",
        "UPDATE data_plane.transaction_authority SET source_kind = 'transaction', authority_rank = 2, "
        "source_snapshot_id = gen_random_uuid() WHERE transaction_id = ",
        "UPDATE data_plane.transaction_authority SET source_kind = 'trade', authority_rank = 3, "
        "source_snapshot_id = gen_random_uuid() WHERE transaction_id = ",
        "DELETE FROM data_plane.transaction_authority WHERE transaction_id = ",
    ],
    ids=["amount", "status", "transaction-authority", "trade-authority", "no-authority"],
)
@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_an_unchanged_source_order_that_would_still_move_a_clock_is_refused_before_any_load(
    dev: Dev, capsys, order, change
) -> None:
    """The source snapshot is the one loaded before; only the stored order differs."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "RUNNING", "FAILED", "RECONCILIATION_FAILED")
    [(projected,)] = dev.plane.sql(
        "SELECT source_id FROM data_plane.canonical_lineage WHERE run_id = %s", cut[-1]
    )
    changed = projected if order == "projected-by-a-cut-off-run" else dev.ids[9]
    dev._order(9, number=0)  # new, so the refused read also had something to load
    rows = {
        table: dev.plane.sql(
            f"SELECT to_jsonb(stored)::text FROM {table} AS stored WHERE transaction_id = {STORED_ORDER}",
            changed,
        )[0][0]
        for table in ("core.transactions", "data_plane.transaction_authority")
    }
    dev.plane.sql(change + STORED_ORDER, changed)

    before, unchanged = dev.runs(), _stored(dev, cut)
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "START step 4 recovery" in output, output
    assert _stored(dev, cut) == unchanged, output[output.index("SECTION6 diff"):]
    assert f"this read would change 1 stored orders, nothing loaded: ['{changed}']" in output
    assert '"order_clocks_changed": {"count": 0' in output and "JUDGED" not in output
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    # Put the stored order back: the same list is settled by one more reread.
    dev.plane.sql(f"DELETE FROM data_plane.transaction_authority WHERE transaction_id = {STORED_ORDER}", changed)
    dev.plane.sql("DELETE FROM core.transactions WHERE source_transaction_id = %s", changed)
    for table, row in rows.items():
        dev.plane.sql(f"INSERT INTO {table} SELECT * FROM jsonb_populate_record(NULL::{table}, %s::jsonb)", row)
    _recover_the_day(dev, capsys, cut)


def test_an_order_that_would_be_quarantined_is_refused_before_any_load(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    documents, order = dev.plane.orders.documents, dev._order(9, number=0)
    documents[order]["state"] = "SIMULATED_UNKNOWN"
    before, unchanged = dev.runs(), _stored(dev, cut)
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "orders would be quarantined, nothing loaded" in output, output
    assert _stored(dev, cut) == unchanged
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    documents[order]["state"] = "TRADE_SUCCESS"
    _recover_the_day(dev, capsys, cut)


def test_an_order_that_changes_after_the_read_does_not_reach_the_pipeline(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    documents, before, clocks = dev.plane.orders.documents, dev.runs(), dev.plane.clocks()
    changed = max(order for order in documents if "-20260110-" in order)  # projected last
    kept = documents[changed]
    with _source_changes(
        dev, "after-the-read", lambda: documents.update({changed: kept | {"amount": 1.0}})
    ) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    assert len(loads) > 1 and loads[-1] == changed and documents[changed]["amount"] == 1.0
    _one_reread_of_the_day(dev, before, cut)
    assert dev.plane.clocks() == clocks


def _wait_for_pg_lock_waiter(dev: Dev, *, locktype: str | None = None, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if locktype is None:
            rows = dev.plane.sql("SELECT 1 FROM pg_locks WHERE NOT granted")
        else:
            rows = dev.plane.sql(
                "SELECT 1 FROM pg_locks WHERE locktype = %s AND NOT granted", locktype
            )
        if rows:
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for a blocked pg_locks waiter (locktype={locktype!r})")


def _target_order(dev: Dev, cut: list[str], order: str) -> str:
    if order == "projected-by-a-cut-off-run":
        [(projected,)] = dev.plane.sql(
            "SELECT source_id FROM data_plane.canonical_lineage WHERE run_id = %s", cut[-1]
        )
        return str(projected)
    return dev.ids[9]


@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_a_concurrent_sql_update_after_the_read_is_serialized_by_the_guarded_transaction(
    dev: Dev, capsys, order
) -> None:
    """The guarded transaction holds row locks across raw load so a concurrent SQL writer cannot race."""
    import psycopg

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    # Part A: non-blocking LockNotAvailable proof at after-the-read
    cut_a = _cut_off_day(dev, "RUNNING", "FAILED", "RECONCILIATION_FAILED")
    target_a = _target_order(dev, cut_a, order)
    dev._order(9, number=0)
    before_a, clocks_a = dev.runs(), dev.plane.clocks()
    lock_errors: list[BaseException] = []

    def try_update_with_timeout() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '150ms'")
            try:
                conn.execute(
                    "UPDATE core.transactions SET net_amount = 1 WHERE source_transaction_id = %s",
                    (target_a,),
                )
            except psycopg.errors.LockNotAvailable as exc:
                lock_errors.append(exc)
                raise

    def probe_lock() -> None:
        with pytest.raises(psycopg.errors.LockNotAvailable):
            try_update_with_timeout()

    with _source_changes(dev, "after-the-read", probe_lock):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut_a))
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    assert len(lock_errors) == 1 and lock_errors[0].sqlstate == "55P03"
    _one_reread_of_the_day(dev, before_a, cut_a)
    after_clocks_a = dev.plane.clocks()
    assert {k: v for k, v in after_clocks_a.items() if k in clocks_a} == clocks_a

    # Part B: two-thread serialization proof at after-the-read on day 2
    cut_b = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED", day=1)
    if order == "projected-by-a-cut-off-run":
        target_b = _target_order(dev, cut_b, order)
    else:
        target_b = dev.ids[10]
    before_b, clocks_b = dev.runs(), dev.plane.clocks()
    writer_error: list[BaseException] = []
    writer_thread: list[threading.Thread] = []

    def start_and_wait_for_writer() -> None:
        def run_update() -> None:
            try:
                with dev.plane.connect() as conn, conn.transaction():
                    conn.execute(
                        "UPDATE core.transactions SET net_amount = 1 WHERE source_transaction_id = %s",
                        (target_b,),
                    )
            except BaseException as exc:  # noqa: BLE001
                writer_error.append(exc)

        thread = threading.Thread(target=run_update, name="concurrent-sql-writer")
        writer_thread.append(thread)
        thread.start()
        _wait_for_pg_lock_waiter(dev)

    with _source_changes(dev, "after-the-read", start_and_wait_for_writer):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut_b))
    assert len(writer_thread) == 1
    writer_thread[0].join(timeout=10.0)
    assert not writer_thread[0].is_alive()
    assert writer_error == []
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    _one_reread_of_the_day(dev, before_b, cut_b, day=1)
    after_clocks = dev.plane.clocks()
    assert after_clocks[target_b] == (clocks_b[target_b][0], clocks_b[target_b][1], Decimal("1"))
    assert {k: v for k, v in after_clocks.items() if k != target_b} == {
        k: v for k, v in clocks_b.items() if k != target_b
    }


@pytest.mark.parametrize("moment", ["before-the-cli", "before-the-read"])
@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_a_stored_order_changed_right_before_the_read_is_refused_before_any_load(
    dev: Dev, capsys, order, moment
) -> None:
    """An external SQL update before judgment is refused before any load, leaving everything intact."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "RUNNING", "FAILED", "RECONCILIATION_FAILED")
    target = _target_order(dev, cut, order)
    dev._order(9, number=0)
    [(original_amount,)] = dev.plane.sql(
        "SELECT net_amount FROM core.transactions WHERE source_transaction_id = %s", target
    )
    snapshot: list[Any] = []
    before = dev.runs()

    def tamper_in_independent_tx() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            conn.execute(
                "UPDATE core.transactions SET net_amount = 1 WHERE source_transaction_id = %s",
                (target,),
            )
        snapshot.append(_stored(dev, cut))

    with _source_changes(dev, moment, tamper_in_independent_tx) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "START step 4 recovery" in output, output
    assert len(snapshot) == 1 and _stored(dev, cut) == snapshot[0], output[output.index("SECTION6 diff"):]
    assert f"this read would change 1 stored orders, nothing loaded: ['{target}']" in output
    assert '"order_clocks_changed": {"count": 0' in output and "JUDGED" not in output
    assert loads == []
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    with dev.plane.connect() as conn, conn.transaction():
        conn.execute(
            "UPDATE core.transactions SET net_amount = %s WHERE source_transaction_id = %s",
            (original_amount, target),
        )
    _recover_the_day(dev, capsys, cut)


def test_a_concurrent_canonical_writer_after_the_read_waits_for_the_guarded_transaction(
    dev: Dev, capsys
) -> None:
    """A concurrent store.apply_batch writer blocks on the canonical advisory lock until commit."""
    from apps.data_platform.contracts import SourceEnvelope

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    target = _target_order(dev, cut, "projected-by-a-cut-off-run")
    doc = dict(dev.plane.orders.documents[target])
    modified = doc | {"amount": 999.0}
    writer_run_id = "00000000-0000-4000-8000-000000000098"
    dev.plane.store.begin_run(
        writer_run_id, SourceKind.ORDERS, "concurrent", None, _at(10, 5)
    )
    envelope = SourceEnvelope(
        source_kind=SourceKind.ORDERS,
        source_id=target,
        source_snapshot_id="00000000-0000-4000-8000-000000000099",
        content_sha256=hashlib.sha256(json.dumps(modified, sort_keys=True, default=str).encode()).hexdigest(),
        source_document=modified,
        source_updated_at=modified["updatedAt"],
        observed_at=_at(10, 5),
        run_id=writer_run_id,
    )
    before, clocks = dev.runs(), dev.plane.clocks()
    writer_error: list[BaseException] = []
    writer_thread: list[threading.Thread] = []

    def start_and_wait_for_canonical_writer() -> None:
        def run_writer() -> None:
            try:
                dev.plane.store.apply_batch(SourceKind.ORDERS, [envelope], partition_key="concurrent")
            except BaseException as exc:  # noqa: BLE001
                writer_error.append(exc)

        thread = threading.Thread(target=run_writer, name="concurrent-canonical-writer")
        writer_thread.append(thread)
        thread.start()
        _wait_for_pg_lock_waiter(dev, locktype="advisory")

    with _source_changes(dev, "after-the-read", start_and_wait_for_canonical_writer):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert len(writer_thread) == 1
    writer_thread[0].join(timeout=10.0)
    assert not writer_thread[0].is_alive()
    assert writer_error == []
    assert "JUDGED step 4 recovery" in output, output
    # The concurrent canonical writer ran strictly after our commit and moved
    # only target's clock to 999.0; Section 6 detects that post-commit change
    # (or passes if Section 6 read ran before the writer committed).
    assert code in (0, 1)
    if code == 1:
        diff = json.loads(output.split("SECTION6 diff step 4 recovery ", 1)[1].splitlines()[0])
        assert {name: entry["count"] for name, entry in diff.items()} == {
            "new_unsettled_runs": 0, "targets_still_unsettled": 0, "original_runs_changed": 0,
            "order_clocks_changed": 1, "approvals_changed": 0,
        }
    _one_reread_of_the_day(dev, before, cut)
    after_clocks = dev.plane.clocks()
    assert after_clocks[target][2] == Decimal("999.0")
    assert {k: v for k, v in after_clocks.items() if k != target} == {
        k: v for k, v in clocks.items() if k != target
    }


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


@pytest.mark.parametrize("race", ["committed-after-for-share", "uncommitted-before-for-share"])
def test_a_concurrent_sql_insert_of_a_missing_order_during_judgment_is_refused_before_any_load(
    dev: Dev, capsys, race
) -> None:
    """A concurrent same-key SQL insert on a missing order is refused before raw load without overwrite."""
    from apps.data_platform.identifiers import store_id_for_place, transaction_id_for_source

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    store_id = store_id_for_place(PLACE)
    assert dev.plane.sql(
        "SELECT 1 FROM core.transactions WHERE transaction_id = %s", new_tx_id
    ) == []
    external_obs = datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC)
    external_ing = datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC)
    external_amount = Decimal("777.00")
    before, before_approvals = dev.runs(), dev.plane.approvals()
    loads: list[str] = []
    snapshot: list[Any] = []
    load = dev.plane.runner._raw_loader.load

    def counted(kind: Any, envelopes: Any) -> Any:
        loads.extend(envelope.source_id for envelope in envelopes)
        return load(kind, envelopes)

    racer_error: list[BaseException] = []
    racer_thread: list[threading.Thread] = []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.plane.runner._raw_loader, "load", counted)
        if race == "committed-after-for-share":
            real_connect = dev.driver._connect
            fired = False

            class _ProxyCursor:
                def __init__(self, cursor: Any) -> None:
                    self._cursor = cursor

                def fetchone(self) -> Any:
                    nonlocal fired
                    row = self._cursor.fetchone()
                    if row is None and not fired:
                        fired = True
                        with dev.plane.connect() as ext_conn, ext_conn.transaction():
                            _insert_external_transaction(
                                ext_conn,
                                new_tx_id,
                                store_id,
                                new_order,
                                amount=external_amount,
                                observation_time=external_obs,
                                ingested_at=external_ing,
                            )
                        snapshot.append(_stored(dev, cut))
                    return row

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._cursor, name)

            class _ProxyConnection:
                def __init__(self, conn: Any) -> None:
                    self._conn = conn

                def execute(self, query: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
                    cursor = self._conn.execute(query, params, *args, **kwargs)
                    if (
                        not fired
                        and "FOR SHARE" in str(query)
                        and params is not None
                        and new_tx_id in params
                    ):
                        return _ProxyCursor(cursor)
                    return cursor

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._conn, name)

            @contextmanager
            def proxied_connect() -> Iterator[Any]:
                with real_connect() as conn:
                    yield _ProxyConnection(conn)

            patch.setattr(dev.driver, "_connect", proxied_connect)
            code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
            assert len(snapshot) == 1
        else:
            inserted_event = threading.Event()

            def run_racer() -> None:
                try:
                    with dev.plane.connect() as racer_conn, racer_conn.transaction():
                        _insert_external_transaction(
                            racer_conn,
                            new_tx_id,
                            store_id,
                            new_order,
                            amount=external_amount,
                            observation_time=external_obs,
                            ingested_at=external_ing,
                        )
                        inserted_event.set()
                        _wait_for_pg_lock_waiter(dev, timeout=10.0)
                except BaseException as exc:  # noqa: BLE001
                    inserted_event.set()
                    racer_error.append(exc)

            thread = threading.Thread(target=run_racer, name="concurrent-sql-inserter")
            racer_thread.append(thread)
            thread.start()
            assert inserted_event.wait(timeout=5.0)
            code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
            thread.join(timeout=10.0)
            assert not thread.is_alive()
            assert racer_error == []

    assert code == 1 and "START step 4 recovery" in output, output
    assert "JUDGED" not in output
    assert f"concurrent insert of stored order '{new_order}', nothing loaded" in output, output
    assert loads == []
    assert dev.plane.sql(
        "SELECT source_transaction_id, gross_amount, net_amount, observation_time, "
        "ingested_at, source_system FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [(new_order, external_amount, external_amount, external_obs, external_ing, "external_sql_writer")]
    if race == "committed-after-for-share":
        assert _stored(dev, cut) == snapshot[0]
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", new_order
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s", new_tx_id
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM fongniao_raw.raw_orders WHERE source_document->>'_id' = %s", new_order
    ) == []
    assert dev.plane.approvals() == before_approvals
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    with dev.plane.connect() as conn, conn.transaction():
        conn.execute("DELETE FROM core.transactions WHERE transaction_id = %s", (new_tx_id,))
    _recover_the_day(dev, capsys, cut)
    assert dev.plane.sql(
        "SELECT source_system, net_amount FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [("fongniao_prod", Decimal("102.25"))]


def test_a_concurrent_sql_insert_after_the_read_is_serialized_by_the_guarded_transaction(
    dev: Dev, capsys
) -> None:
    """A newly inserted order holds its unique-key write lock across raw load until commit."""
    import psycopg

    from apps.data_platform.identifiers import store_id_for_place, transaction_id_for_source

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    store_id = store_id_for_place(PLACE)
    before = dev.runs()
    lock_errors: list[BaseException] = []

    def try_insert_with_timeout() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '150ms'")
            try:
                _insert_external_transaction(
                    conn,
                    new_tx_id,
                    store_id,
                    new_order,
                    amount=Decimal("777.00"),
                    observation_time=datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC),
                    ingested_at=datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC),
                )
            except psycopg.errors.LockNotAvailable as exc:
                lock_errors.append(exc)
                raise

    def probe_insert() -> None:
        with pytest.raises(psycopg.errors.LockNotAvailable):
            try_insert_with_timeout()

    with _source_changes(dev, "after-the-read", probe_insert):
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    assert len(lock_errors) == 1 and lock_errors[0].sqlstate == "55P03"
    _one_reread_of_the_day(dev, before, cut)
    assert dev.plane.sql(
        "SELECT source_system, net_amount FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [("fongniao_prod", Decimal("102.25"))]


def _empty_failed_day(dev: Dev, *, day: int = 0) -> str:
    """Record a FAILED proof-day run with processed_count=0 and no lineage or quarantine."""
    from uuid import uuid4

    start, end = PROOF_DAYS[day]
    window = BackfillWindow(start, end, "x").with_orders_business_day_key()
    run_id = str(uuid4())
    started = datetime.now(UTC) - timedelta(hours=2)
    finished = started + timedelta(minutes=1)
    dev.plane.sql(
        "INSERT INTO data_plane.ingestion_runs ("
        "run_id, source_database, source_kind, partition_key, status, "
        "window_start, window_end, processed_count, valid_loaded, quarantined_count, "
        "reconciled, partition_complete, error_type, error_message, started_at, finished_at"
        ") VALUES (%s, 'fongniao_prod', 'orders', %s, 'FAILED', %s, %s, 0, 0, 0, "
        "FALSE, FALSE, 'SimulatedFailure', 'SIMULATED', %s, %s)",
        run_id, window.partition_key, start, end, started, finished,
    )
    assert dev.plane.sql(
        "SELECT processed_count, valid_loaded, quarantined_count "
        "FROM data_plane.ingestion_runs WHERE run_id = %s",
        run_id,
    ) == [(0, 0, 0)]
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE run_id = %s", run_id
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.quarantined_records WHERE run_id = %s", run_id
    ) == []
    return run_id


def _inject_quarantine(dev: Dev, run_id: str, quarantine_kind: str) -> None:
    if quarantine_kind == "quarantined-record":
        dev.plane.sql(
            "INSERT INTO data_plane.quarantined_records (source_snapshot_id, source_kind, source_id, "
            "content_sha256, run_id, partition_key, reason_code, reason_detail) VALUES "
            "(gen_random_uuid(), 'orders', 'order-q', 'q', %s, 'k', 'INVALID_AMOUNT', 'SIMULATED')",
            run_id,
        )
    elif quarantine_kind == "quarantined-count":
        dev.plane.sql(
            "UPDATE data_plane.ingestion_runs SET quarantined_count = 1 WHERE run_id = %s",
            run_id,
        )
    else:
        raise ValueError(f"unknown quarantine_kind: {quarantine_kind}")


def _clear_quarantine(dev: Dev, run_id: str) -> None:
    dev.plane.sql("DELETE FROM data_plane.quarantined_records WHERE run_id = %s", run_id)
    dev.plane.sql(
        "UPDATE data_plane.ingestion_runs SET quarantined_count = 0 WHERE run_id = %s",
        run_id,
    )


@contextmanager
def _after_source_read(dev: Dev, action: Any) -> Iterator[list[str]]:
    """Run ``action`` immediately after the source iterator yields its last envelope."""
    real_iter = MongoSource.iter_envelopes
    loads: list[str] = []
    pending = [action]
    load = dev.plane.runner._raw_loader.load

    def counted(kind: Any, envelopes: Any) -> Any:
        loads.extend(envelope.source_id for envelope in envelopes)
        return load(kind, envelopes)

    def hooked(
        self: Any,
        kind: Any,
        window: Any,
        *,
        run_id: str,
        resume_after: str | None,
        limit: int,
    ) -> Iterator[Any]:
        yield from real_iter(
            self, kind, window, run_id=run_id, resume_after=resume_after, limit=limit
        )
        if pending and kind is SourceKind.ORDERS:
            pending.pop()()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.plane.runner._raw_loader, "load", counted)
        patch.setattr(MongoSource, "iter_envelopes", hooked)
        yield loads
    assert not pending


@pytest.mark.parametrize("recover_mode", ["omitted", "listed"])
@pytest.mark.parametrize("quarantine_kind", ["quarantined-record", "quarantined-count"])
def test_quarantined_only_failed_run_before_planning_refuses_before_any_load(
    dev: Dev, capsys, quarantine_kind, recover_mode
) -> None:
    """processed_count=0, no lineage, quarantine-only FAILED with changed source order."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    failed = _empty_failed_day(dev)
    _inject_quarantine(dev, failed, quarantine_kind)
    documents = dev.plane.orders.documents
    target = dev.ids[9]
    kept = documents[target]
    documents[target] = kept | {"amount": 1.0}
    recover = "" if recover_mode == "omitted" else failed
    before, unchanged = dev.runs(), _stored(dev, [failed])
    load = dev.plane.runner._raw_loader.load
    loads: list[str] = []

    def counted(kind: Any, envelopes: Any) -> Any:
        loads.extend(envelope.source_id for envelope in envelopes)
        return load(kind, envelopes)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.plane.runner._raw_loader, "load", counted)
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=recover)

    assert code == 1, output
    assert "JUDGED" not in output
    assert loads == []
    assert failed in dev.plane.unsettled()
    if recover_mode == "omitted":
        assert f"set RECOVER_RUN_ID to {failed}" in output, output
        assert dev.runs() == before
        assert _stored(dev, [failed]) == unchanged
    else:
        assert f"this read would change 1 stored orders, nothing loaded: ['{target}']" in output, output
        assert '"order_clocks_changed": {"count": 0' in output
        assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
        assert _stored(dev, [failed]) == unchanged

    _clear_quarantine(dev, failed)
    documents[target] = kept
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 0 and dev.plane.unsettled() == set(), output


@pytest.mark.parametrize(
    "context",
    ["plain-omitted-changed-order", "recovery-omitted-alongside-cutoff"],
)
@pytest.mark.parametrize("quarantine_kind", ["quarantined-record", "quarantined-count"])
def test_quarantined_only_failed_run_appearing_after_source_read_refuses_before_any_load(
    dev: Dev, capsys, quarantine_kind, context
) -> None:
    """Quarantine added after source read on an initially-empty FAILED run refuses before raw load."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    failed = _empty_failed_day(dev)
    documents = dev.plane.orders.documents
    target = dev.ids[9]
    kept = documents[target]
    if context == "plain-omitted-changed-order":
        recover_ids: list[str] = []
        documents[target] = kept | {"amount": 1.0}
    else:
        recover_ids = _cut_off_day(dev, "FAILED")
    watched = [failed, *recover_ids]
    before = dev.runs()
    snapshot: list[Any] = []

    def mutate_after_read() -> None:
        _inject_quarantine(dev, failed, quarantine_kind)
        snapshot.append(_stored(dev, watched))

    with _after_source_read(dev, mutate_after_read) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(recover_ids))

    assert code == 1, output
    assert "JUDGED" not in output
    assert loads == []
    assert f"unlisted runs of this day need approval, nothing loaded: ['{failed}']" in output, output
    assert len(snapshot) == 1 and _stored(dev, watched) == snapshot[0]
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    assert failed in dev.plane.unsettled()
    assert set(recover_ids) <= dev.plane.unsettled()

    _clear_quarantine(dev, failed)
    documents[target] = kept
    if recover_ids:
        _recover_the_day(dev, capsys, recover_ids)
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 0 and dev.plane.unsettled() == set(), output


@pytest.mark.parametrize("quarantine_kind", ["quarantined-record", "quarantined-count"])
def test_listed_run_quarantined_after_source_read_with_changed_order_refuses_before_any_load(
    dev: Dev, capsys, quarantine_kind
) -> None:
    """Listed FAILED run quarantined after source read with changed order refuses before raw load."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED")
    documents = dev.plane.orders.documents
    target = dev.ids[9]
    kept = documents[target]
    documents[target] = kept | {"amount": 1.0}
    before = dev.runs()
    snapshot: list[Any] = []

    def mutate_after_read() -> None:
        _inject_quarantine(dev, cut[0], quarantine_kind)
        snapshot.append(_stored(dev, cut))

    with _after_source_read(dev, mutate_after_read) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert code == 1, output
    assert "JUDGED" not in output
    assert loads == []
    assert f"this read would change 1 stored orders, nothing loaded: ['{target}']" in output, output
    assert len(snapshot) == 1 and _stored(dev, cut) == snapshot[0]
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    assert set(cut) <= dev.plane.unsettled()

    _clear_quarantine(dev, cut[0])
    documents[target] = kept
    _recover_the_day(dev, capsys, cut)


@pytest.mark.parametrize("anomaly", ["valid-loaded-nonzero", "finished-at-null"])
def test_empty_failed_run_boundary_matches_settlement_view(dev: Dev, capsys, anomaly) -> None:
    """FAILED with processed_count=0 but valid_loaded>0 or NULL finished_at needs approval."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    failed = _empty_failed_day(dev)
    if anomaly == "valid-loaded-nonzero":
        dev.plane.sql(
            "UPDATE data_plane.ingestion_runs SET valid_loaded = 1 WHERE run_id = %s", failed
        )
    else:
        dev.plane.sql(
            "UPDATE data_plane.ingestion_runs SET finished_at = NULL WHERE run_id = %s", failed
        )
    before, unchanged = dev.runs(), _stored(dev, [failed])
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 1 and f"set RECOVER_RUN_ID to {failed}" in output, output
    assert "START" not in output
    assert dev.runs() == before and _stored(dev, [failed]) == unchanged

    # Restoring genuine empty-failure invariants lets step 4 proceed without RECOVER_RUN_ID.
    dev.plane.sql(
        "UPDATE data_plane.ingestion_runs SET valid_loaded = 0, "
        "finished_at = started_at + interval '1 minute' WHERE run_id = %s",
        failed,
    )
    code, output = dev.operate("reread", capsys, "4-4")
    assert code == 0 and dev.plane.unsettled() == set(), output


def test_an_uncommitted_concurrent_insert_that_rolls_back_allows_recovery(
    dev: Dev, capsys
) -> None:
    """When a concurrent same-key INSERT rolls back, ensured_transaction returns True and recovers."""
    from apps.data_platform.identifiers import store_id_for_place, transaction_id_for_source

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    store_id = store_id_for_place(PLACE)
    before = dev.runs()
    inserted_event = threading.Event()
    racer_error: list[BaseException] = []

    class _RacerRollback(RuntimeError):
        pass

    def run_racer_and_rollback() -> None:
        try:
            with dev.plane.connect() as racer_conn, racer_conn.transaction():
                _insert_external_transaction(
                    racer_conn,
                    new_tx_id,
                    store_id,
                    new_order,
                    amount=Decimal("777.00"),
                    observation_time=datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC),
                    ingested_at=datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC),
                )
                inserted_event.set()
                _wait_for_pg_lock_waiter(dev, timeout=10.0)
                raise _RacerRollback("rollback concurrent insert")
        except _RacerRollback:
            pass
        except BaseException as exc:  # noqa: BLE001
            inserted_event.set()
            racer_error.append(exc)

    thread = threading.Thread(target=run_racer_and_rollback, name="concurrent-insert-rollback")
    thread.start()
    assert inserted_event.wait(timeout=5.0)
    code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert racer_error == []
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    _one_reread_of_the_day(dev, before, cut)
    assert dev.plane.sql(
        "SELECT source_system, net_amount FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [("fongniao_prod", Decimal("102.25"))]


def test_a_concurrent_insert_of_a_different_order_during_judgment_succeeds(
    dev: Dev, capsys
) -> None:
    """A concurrent INSERT of a different transaction_id does not conflict and stays intact."""
    from apps.data_platform.identifiers import store_id_for_place, transaction_id_for_source

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    other_order = f"{PLACE}-ORD-20260110-OTHER"
    other_tx_id = transaction_id_for_source(other_order)
    store_id = store_id_for_place(PLACE)
    other_obs = datetime(2026, 2, 2, 1, 2, 3, tzinfo=UTC)
    other_ing = datetime(2026, 2, 2, 4, 5, 6, tzinfo=UTC)
    before = dev.runs()
    real_connect = dev.driver._connect
    fired = False

    class _ProxyCursor:
        def __init__(self, cursor: Any) -> None:
            self._cursor = cursor

        def fetchone(self) -> Any:
            nonlocal fired
            row = self._cursor.fetchone()
            if row is None and not fired:
                fired = True
                with dev.plane.connect() as ext_conn, ext_conn.transaction():
                    _insert_external_transaction(
                        ext_conn,
                        other_tx_id,
                        store_id,
                        other_order,
                        amount=Decimal("555.00"),
                        observation_time=other_obs,
                        ingested_at=other_ing,
                    )
            return row

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cursor, name)

    class _ProxyConnection:
        def __init__(self, conn: Any) -> None:
            self._conn = conn

        def execute(self, query: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
            cursor = self._conn.execute(query, params, *args, **kwargs)
            if (
                not fired
                and "FOR SHARE" in str(query)
                and params is not None
                and new_tx_id in params
            ):
                return _ProxyCursor(cursor)
            return cursor

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    @contextmanager
    def proxied_connect() -> Iterator[Any]:
        with real_connect() as conn:
            yield _ProxyConnection(conn)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.driver, "_connect", proxied_connect)
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert fired
    assert code == 0 and "JUDGED step 4 recovery" in output, output
    _one_reread_of_the_day(dev, before, cut)
    assert dev.plane.sql(
        "SELECT source_system, net_amount FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [("fongniao_prod", Decimal("102.25"))]
    assert dev.plane.sql(
        "SELECT source_system, net_amount, observation_time, ingested_at "
        "FROM core.transactions WHERE transaction_id = %s",
        other_tx_id,
    ) == [("external_sql_writer", Decimal("555.00"), other_obs, other_ing)]


@pytest.mark.parametrize("fake_return", [None, 1, "yes"])
def test_a_missing_upsert_insert_result_refuses_and_rolls_back_before_any_load(
    dev: Dev, capsys, fake_return
) -> None:
    """If store._upsert_transaction does not return a bool singleton, refuse and roll back."""
    from apps.data_platform.identifiers import transaction_id_for_source
    from apps.data_platform.store import PsycopgCanonicalStore

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    before, unchanged = dev.runs(), _stored(dev, cut)
    real_upsert = PsycopgCanonicalStore._upsert_transaction
    loads: list[str] = []
    load = dev.plane.runner._raw_loader.load

    def counted(kind: Any, envelopes: Any) -> Any:
        loads.extend(envelope.source_id for envelope in envelopes)
        return load(kind, envelopes)

    def non_bool_upsert(self: Any, conn: Any, env: Any, proj: Any) -> Any:
        real_upsert(self, conn, env, proj)
        return fake_return

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.plane.runner._raw_loader, "load", counted)
        patch.setattr(PsycopgCanonicalStore, "_upsert_transaction", non_bool_upsert)
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert code == 1 and "JUDGED" not in output, output
    assert "did not return an insert result" in output, output
    assert loads == []
    assert _stored(dev, cut) == unchanged
    assert dev.plane.sql(
        "SELECT 1 FROM core.transactions WHERE transaction_id = %s", new_tx_id
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", new_order
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s", new_tx_id
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM fongniao_raw.raw_orders WHERE source_document->>'_id' = %s", new_order
    ) == []
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    assert set(cut) <= dev.plane.unsettled()


def test_driver_does_not_duplicate_transaction_insert_sql() -> None:
    """Driver must rely on store._upsert_transaction instead of copying its INSERT SQL."""
    assert "INSERT INTO core.transactions" not in DRIVER.read_text()


@pytest.mark.parametrize("moment", ["before-the-cli", "before-the-read"])
@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_a_baseline_order_deleted_before_projection_is_refused_before_any_load(
    dev: Dev, capsys, order, moment
) -> None:
    """Deleting a baseline order before projection must refuse before raw load and not recreate it."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    target = _target_order(dev, cut, order)
    new_order = dev._order(9, number=0)  # sorted first, verifies earlier new rows roll back too
    saved_rows = {
        table: dev.plane.sql(
            f"SELECT to_jsonb(stored)::text FROM {table} AS stored WHERE transaction_id = {STORED_ORDER}",
            target,
        )[0][0]
        for table in ("core.transactions", "data_plane.transaction_authority")
    }
    before = dev.runs()
    snapshot: list[Any] = []

    def remove_stored_order() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            conn.execute(
                f"DELETE FROM data_plane.transaction_authority WHERE transaction_id = {STORED_ORDER}",
                (target,),
            )
            conn.execute("DELETE FROM core.transactions WHERE source_transaction_id = %s", (target,))
        snapshot.append(_stored(dev, cut))

    with _source_changes(dev, moment, remove_stored_order) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert code == 1 and "START step 4 recovery" in output, output
    assert "JUDGED" not in output
    assert f"baseline stored order '{target}' is missing before projection, nothing loaded" in output, output
    assert loads == []
    assert dev.plane.clocks().get(target) is None
    assert dev.plane.sql(
        "SELECT 1 FROM core.transactions WHERE source_transaction_id = %s", new_order
    ) == []
    assert len(snapshot) == 1 and _stored(dev, cut) == snapshot[0], output[output.index("SECTION6 diff"):]
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    assert '"order_clocks_changed": {"count": 1' in output, output

    for table, row in saved_rows.items():
        dev.plane.sql(f"INSERT INTO {table} SELECT * FROM jsonb_populate_record(NULL::{table}, %s::jsonb)", row)
    _recover_the_day(dev, capsys, cut)


@pytest.mark.parametrize("moment", ["before-the-cli", "before-the-read"])
@pytest.mark.parametrize("order", ["projected-by-a-cut-off-run", "loaded-earlier"])
def test_a_baseline_order_clock_changed_before_projection_is_refused_before_any_load(
    dev: Dev, capsys, order, moment
) -> None:
    """Altering a baseline order's clocks before projection must refuse before any raw load."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    target = _target_order(dev, cut, order)
    dev._order(9, number=0)
    [(orig_obs, orig_ing)] = dev.plane.sql(
        "SELECT observation_time, ingested_at FROM core.transactions WHERE source_transaction_id = %s",
        target,
    )
    before = dev.runs()
    snapshot: list[Any] = []

    def shift_clocks() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            conn.execute(
                "UPDATE core.transactions "
                "SET observation_time = observation_time + interval '1 second', "
                "ingested_at = ingested_at + interval '1 second' "
                "WHERE source_transaction_id = %s",
                (target,),
            )
        snapshot.append(_stored(dev, cut))

    with _source_changes(dev, moment, shift_clocks) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert code == 1 and "START step 4 recovery" in output, output
    assert "JUDGED" not in output
    assert loads == []
    assert f"baseline stored order '{target}' clock changed before projection, nothing loaded" in output, output
    assert len(snapshot) == 1 and _stored(dev, cut) == snapshot[0], output[output.index("SECTION6 diff"):]
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    with dev.plane.connect() as conn, conn.transaction():
        conn.execute(
            "UPDATE core.transactions SET observation_time = %s, ingested_at = %s "
            "WHERE source_transaction_id = %s",
            (orig_obs, orig_ing, target),
        )
    _recover_the_day(dev, capsys, cut)


@pytest.mark.parametrize("moment", ["before-the-cli", "before-the-read"])
def test_a_concurrent_sql_insert_before_for_share_is_refused_before_any_load(
    dev: Dev, capsys, moment
) -> None:
    """An order absent at baseline that appears before FOR SHARE is refused before raw load."""
    from apps.data_platform.identifiers import store_id_for_place, transaction_id_for_source

    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    new_order = dev._order(9, number=0)
    new_tx_id = transaction_id_for_source(new_order)
    store_id = store_id_for_place(PLACE)
    assert dev.plane.sql(
        "SELECT 1 FROM core.transactions WHERE transaction_id = %s", new_tx_id
    ) == []
    external_obs = datetime(2026, 2, 1, 1, 2, 3, tzinfo=UTC)
    external_ing = datetime(2026, 2, 1, 4, 5, 6, tzinfo=UTC)
    external_amount = Decimal("777.00")
    before, before_approvals = dev.runs(), dev.plane.approvals()
    snapshot: list[Any] = []

    def insert_externally() -> None:
        with dev.plane.connect() as conn, conn.transaction():
            _insert_external_transaction(
                conn,
                new_tx_id,
                store_id,
                new_order,
                amount=external_amount,
                observation_time=external_obs,
                ingested_at=external_ing,
            )
        snapshot.append(_stored(dev, cut))

    with _source_changes(dev, moment, insert_externally) as loads:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))

    assert code == 1 and "START step 4 recovery" in output, output
    assert "JUDGED" not in output
    assert loads == []
    assert f"concurrent insert of stored order '{new_order}', nothing loaded" in output, output
    assert dev.plane.sql(
        "SELECT source_transaction_id, gross_amount, net_amount, observation_time, "
        "ingested_at, source_system FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [(new_order, external_amount, external_amount, external_obs, external_ing, "external_sql_writer")]
    assert len(snapshot) == 1 and _stored(dev, cut) == snapshot[0], output[output.index("SECTION6 diff"):]
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.canonical_lineage WHERE source_id = %s", new_order
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM data_plane.transaction_authority WHERE transaction_id = %s", new_tx_id
    ) == []
    assert dev.plane.sql(
        "SELECT 1 FROM fongniao_raw.raw_orders WHERE source_document->>'_id' = %s", new_order
    ) == []
    assert dev.plane.approvals() == before_approvals
    assert set(cut) <= dev.plane.unsettled()
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"

    with dev.plane.connect() as conn, conn.transaction():
        conn.execute("DELETE FROM core.transactions WHERE transaction_id = %s", (new_tx_id,))
    _recover_the_day(dev, capsys, cut)
    assert dev.plane.sql(
        "SELECT source_system, net_amount FROM core.transactions WHERE transaction_id = %s",
        new_tx_id,
    ) == [("fongniao_prod", Decimal("102.25"))]


def test_a_raw_load_failure_after_judgment_rolls_back_the_pending_projection(dev: Dev, capsys) -> None:
    """If raw loading fails after judgment, the open canonical transaction rolls back completely."""
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    dev._order(9, number=0)  # new row inserted inside the guarded transaction
    before, unchanged = dev.runs(), _stored(dev, cut)
    loader = dev.plane.runner._raw_loader
    loader.failure = ConnectionError("lost during raw load")
    try:
        code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    finally:
        loader.failure = None
    assert code == 1 and "JUDGED step 4 recovery" in output, output
    assert "failed; no later step was started" in output
    assert _stored(dev, cut) == unchanged
    assert dev.runs()[:-1] == before and dev.runs()[-1][1] == "FAILED"
    assert set(cut) <= dev.plane.unsettled()
    _recover_the_day(dev, capsys, cut)


def test_a_day_that_outgrows_one_batch_after_the_count_is_refused_before_any_load(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-3")[0] == 0
    cut = _cut_off_day(dev, "FAILED", "RECONCILIATION_FAILED")
    window = BackfillWindow(*PROOF_DAYS[0], "count")
    limit = dev.source.count(SourceKind.ORDERS, window)
    before, clocks, approvals = dev.runs(), dev.plane.clocks(), dev.plane.approvals()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.driver, "BATCH_SIZE", limit)
        with _source_changes(dev, "before-the-read", lambda: dev._order(9, number=99)) as loads:
            code, output = dev.operate("reread", capsys, "4-4", RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and f"the source has more than {limit} orders, nothing loaded" in output, output
    assert loads == [] and dev.runs()[:-1] == before
    assert dev.plane.clocks() == clocks and dev.plane.approvals() == approvals
    _recover_the_day(dev, capsys, cut)


MONTH = "4-4"


def _whole_month(dev: Dev, capsys: Any) -> str:
    """The shape of step 33, after steps 1-3: 31 days, and the day after is already loaded."""
    for offset in range(12, 33):
        dev._order(offset)
    dev.plane.historical_run(_window(28, 33), days_ago=9)
    stranded = _failed_reconciliation(dev.plane, _window(0, 31), valid=0, days_ago=8)
    dev.monkeypatch.setattr(dev.driver, "STRANDED_RUNS", (dev.failed, stranded))
    document = json.loads((dev.evidence / "reread-plan.json").read_text())
    document["steps"].append({"step": 4, "kind": "approved_settlement", "start": "2026-01-01",
                              "end": "2026-02-01", "settles": [stranded]})
    dev.publish("reread-plan.json", document)
    code, output = dev.operate("reread", capsys, "1-3")
    assert code == 0, output
    assert dev.plane.unsettled() == {stranded}
    return stranded


@contextmanager
def _reread_ends(dev: Dev, state: str, *, load: int = 1) -> Iterator[None]:
    """The given reread of this block projects its orders and then ends in this state."""
    store, calls = dev.plane.store, itertools.count(1)
    reconcile = store.reconcile

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        if next(calls) != load:
            return reconcile(*args, **kwargs)
        if state == "RECONCILIATION_FAILED":
            result = reconcile(*args, **kwargs)
            return replace(result, raw_count=result.raw_count + 1)
        raise ConnectionError("lost")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "reconcile", interrupted)
        if state == "RUNNING":
            patch.setattr(store, "fail_run", lambda *_args, **_kwargs: None)
        yield


def _cut_off(
    dev: Dev, state: str, window: tuple[datetime, datetime] = (_at(0), _at(31)), *, late: int = 5
) -> str:
    """A reread of the window that projected a new order and ended in this state."""
    order = dev._order(late, number=len(dev.plane.orders.documents) + 1)
    known, (start, end) = {run for run, _ in dev.runs()}, window
    with _reread_ends(dev, state), pytest.raises((ConnectionError, RuntimeError)):
        backfill.main([
            "--kind", "orders", "--no-resume", "--start", start.isoformat(), "--end", end.isoformat(),
            "--partition-days", str((end - start).days), "--max-partitions", "1",
        ])
    [(run, status)] = [row for row in dev.runs() if row[0] not in known]
    assert status == state
    assert (order, run) in dev.plane.sql("SELECT source_id, run_id::text FROM data_plane.canonical_lineage")
    return run


def _days_read(dev: Dev, before: list[tuple[Any, ...]], first: int = 0) -> list[int]:
    """The window length of every run recorded since, oldest first."""
    rows = dev.plane.sql(
        "SELECT run_id::text, window_start, window_end FROM data_plane.ingestion_runs ORDER BY started_at"
    )
    known = {run for run, _ in before}
    assert all(start == _at(first) for run, start, _ in rows if run not in known)
    return [(end - start).days for run, start, end in rows if run not in known]


@pytest.mark.parametrize("state", ["RUNNING", "FAILED", "RECONCILIATION_FAILED"])
def test_a_cut_off_whole_month_step_is_recovered(dev: Dev, capsys, state) -> None:
    plane = dev.plane
    stranded = _whole_month(dev, capsys)
    cut = _cut_off(dev, state)
    recorded = plane.approvals()

    def refused(message: str, **inputs: str) -> None:
        before = dev.runs()
        code, output = dev.operate("reread", capsys, MONTH, **inputs)
        assert code == 1 and message in output, output
        assert "START" not in output
        assert dev.runs() == before and plane.approvals() == recorded

    if state == "RUNNING":
        refused("started in the last 24 hours", RECOVER_RUN_ID=cut)
        _age(dev, cut)
    refused(f"set RECOVER_RUN_ID to {cut}")
    refused(f"set RECOVER_RUN_ID to {cut}", RECOVER_RUN_ID=stranded)
    refused(f"set RECOVER_RUN_ID to {cut}", RECOVER_RUN_ID=f"{cut},{stranded}")
    for name in APPROVAL:
        refused(f"missing approval inputs: {name}", RECOVER_RUN_ID=cut, **{name: ""})
    # The CLI itself keeps the limit the tool relies on.
    before = dev.runs()
    for name, value in APPROVAL.items():
        dev.monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="between 1 and 32"):
        backfill.main(dev.driver.Write("x", _at(0), _at(33), 33, settle=(cut,)).argv())
    assert dev.runs() == before and plane.approvals() == recorded

    originals, clocks = plane.runs(dev.failed, stranded, cut), plane.clocks()
    code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 0 and "RESULT: OK" in output, output
    assert plane.unsettled() == set()
    added = sorted(run for run, in plane.approvals())
    # The longer window contains the day after, whose orders were loaded before
    # the cut-off reread: a failed reconciliation is only reproduced by its own.
    if state == "RECONCILIATION_FAILED":
        assert _days_read(dev, before) == [31]
        assert added == sorted([dev.failed, stranded, cut])
    else:
        assert _days_read(dev, before) == [32, 31]
        assert added == sorted([dev.failed, stranded, cut, cut])
    assert plane.runs(dev.failed, stranded, cut) == originals
    assert {key: value for key, value in plane.clocks().items() if key in clocks} == clocks
    finished = dev.runs()
    code, output = dev.operate("reread", capsys, MONTH)
    assert code == 0 and "SKIP step 4" in output
    code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 1 and "nothing is left to recover" in output
    assert dev.runs() == finished


def test_a_whole_month_recovery_yields_between_its_rereads_and_continues(dev: Dev, capsys) -> None:
    stranded = _whole_month(dev, capsys)
    cut = _cut_off(dev, "FAILED")
    before = dev.runs()
    main = backfill.main

    def stop_after(argv: Any) -> int:
        dev.tags = [dev.driver.STOP_TAG]
        return main(argv)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backfill, "main", stop_after)
        code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 0 and "PAUSED next_step=4 (stop tag" in output, output
    assert _days_read(dev, before) == [32] and dev.plane.unsettled() == {stranded}

    halfway = dev.runs()

    def held(message: str, code: int = 0, **inputs: str) -> None:
        actual, output = dev.operate("reread", capsys, MONTH, **({"RECOVER_RUN_ID": cut} | inputs))
        assert actual == code and message in output, output
        assert dev.runs() == halfway

    dev.tags, dev.active = [], {"seed-dev-orders-daily.yml": [{"id": 2, "status": "pending"}]}
    held("PAUSED next_step=4 (the daily feed is waiting")
    dev.active = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dev.driver, "BUDGET_SECONDS", 60)
        held("PAUSED next_step=4 (the next step would not end")
    # The second reread lists the cut-off run again, so it has to be named again.
    held(f"set RECOVER_RUN_ID to {cut}", 1, RECOVER_RUN_ID="")

    code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 0 and "RESULT: OK" in output, output
    assert _days_read(dev, before) == [32, 31]
    assert dev.plane.unsettled() == set()


@pytest.mark.parametrize("load", [1, 2], ids=["longer-window", "own-window"])
def test_a_whole_month_recovery_killed_itself_can_be_recovered(dev: Dev, capsys, load) -> None:
    _whole_month(dev, capsys)
    cut = _cut_off(dev, "FAILED")
    known = {run for run, _ in dev.runs()}
    with _runner_lost(dev, load=load):
        code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 1 and "failed; no later step was started" in output
    [again] = {run for run, status in dev.runs() if status == "RUNNING"} - known
    _age(dev, again)

    before = dev.runs()
    code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=cut)
    assert code == 1 and dev.runs() == before
    named = output.split("set RECOVER_RUN_ID to ", 1)[1].splitlines()[0].rstrip(")")
    assert set(named.split(",")) == {cut, again}
    code, output = dev.operate("reread", capsys, MONTH, RECOVER_RUN_ID=named)
    assert code == 0 and "RESULT: OK" in output, output
    assert _days_read(dev, before) == [32, 31]
    assert dev.plane.unsettled() == set()


def test_a_whole_month_step_that_failed_empty_is_just_run_again(dev: Dev, capsys) -> None:
    stranded = _whole_month(dev, capsys)
    loader = dev.plane.runner._raw_loader
    loader.failure = ConnectionError("lost")
    assert dev.operate("reread", capsys, MONTH)[0] == 1
    loader.failure = None
    assert dev.runs()[-1][1] == "FAILED"
    before = dev.runs()
    code, output = dev.operate("reread", capsys, MONTH)
    assert code == 0, output
    assert _days_read(dev, before) == [31]
    assert sorted(dev.plane.approvals()) == sorted([(dev.failed,), (stranded,)])
    assert dev.plane.unsettled() == set()


def _refused_without_a_write(dev: Dev, capsys: Any, scope: str, cut: list[str], other: str) -> None:
    """A missing or an extra run, or no approval, stops the tool before any write."""
    before, recorded = dev.runs(), dev.plane.approvals()
    wrong = [cut[:-1], cut[1:], [*cut, other], [*cut, cut[0]]]
    for names in (",".join(runs) for runs in wrong):
        code, output = dev.operate("reread", capsys, scope, RECOVER_RUN_ID=names)
        assert code == 1 and sorted(_hint(output).split(",")) == sorted(cut), output
        assert "START" not in output
    for name in APPROVAL:
        code, output = dev.operate(
            "reread", capsys, scope, **{"RECOVER_RUN_ID": ",".join(cut), name: ""}
        )
        assert code == 1 and f"missing approval inputs: {name}" in output, output
    assert dev.runs() == before and dev.plane.approvals() == recorded


def _approved_step(dev: Dev, capsys: Any, shape: str) -> str:
    """Step 4 of the plan, days 5-10, in the shape of a step of the real plan.

    The day after its window was loaded before its own run, as it was in dev.
    """
    plane, window = dev.plane, _window(5, 11)
    plane.historical_run(_window(11, 12), days_ago=9)
    if shape == "53":
        run = _failed_reconciliation(plane, window, valid=1, days_ago=8)
    elif shape == "22":
        run = plane.historical_run(window, days_ago=8, limit=3, **FAILED)
    elif shape == "24":
        run = _running(plane, window, limit=3, days_ago=8)
    else:  # 54: recorded without a window, under a label that ends a day earlier
        run = _running(plane, window, limit=3, days_ago=8, partition_key="2026-01-06__2026-01-11", **LEGACY)
    dev.monkeypatch.setattr(dev.driver, "STRANDED_RUNS", (dev.failed, run))
    document = json.loads((dev.evidence / "reread-plan.json").read_text())
    document["steps"].append({"step": 4, "kind": "approved_settlement", "start": "2026-01-06",
                              "end": "2026-01-12", "settles": [run]})
    dev.publish("reread-plan.json", document)
    code, output = dev.operate("reread", capsys, "1-3")
    assert code == 0, output
    assert plane.unsettled() == {run}
    return run


@pytest.mark.parametrize("state", ["RUNNING", "FAILED", "RECONCILIATION_FAILED"])
@pytest.mark.parametrize("shape", ["22", "24", "53", "54"])
def test_a_cut_off_approved_step_is_recovered(dev: Dev, capsys, shape, state) -> None:
    plane, window = dev.plane, (_at(5), _at(11))
    original = _approved_step(dev, capsys, shape)
    cut = _cut_off(dev, state, window, late=6)
    if state == "RUNNING":
        _age(dev, cut)
    _refused_without_a_write(dev, capsys, "4-4", [cut], original)
    before, kept, clocks = dev.runs(), plane.runs(dev.failed, original, cut), plane.clocks()
    recorded = plane.approvals()
    assert _follow_the_hints(dev, capsys, "4-4") == [cut]
    assert plane.unsettled() == set()
    exact = state == "RECONCILIATION_FAILED"
    assert _days_read(dev, before, 5) == ([6] if exact else [7, 6])
    assert sorted(plane.approvals()) == sorted(
        [*recorded, (original,), (cut,), *([] if exact else [(cut,)])]
    )
    assert plane.runs(dev.failed, original, cut) == kept
    assert {key: value for key, value in plane.clocks().items() if key in clocks} == clocks


SEVERAL = [
    ("RECONCILIATION_FAILED", "RUNNING"),
    ("RUNNING", "RECONCILIATION_FAILED"),
    ("RECONCILIATION_FAILED", "FAILED"),
    ("FAILED", "RECONCILIATION_FAILED"),
    ("RECONCILIATION_FAILED", "RECONCILIATION_FAILED"),
    ("RECONCILIATION_FAILED", "RUNNING", "RECONCILIATION_FAILED"),
    ("FAILED", "RUNNING"),
]


@pytest.mark.parametrize("kind", ["plain", "approved"])
@pytest.mark.parametrize("states", SEVERAL, ids="+".join)
def test_a_step_cut_off_several_times_is_recovered(dev: Dev, capsys, kind, states) -> None:
    """Every reread found new orders; the day after the window was loaded before."""
    plain = kind == "plain"
    window, scope, late = ((_at(0), _at(4)), "1-1", 1) if plain else ((_at(5), _at(11)), "4-4", 6)
    original = None if plain else _approved_step(dev, capsys, "53")
    others = dev.plane.unsettled() - {original, dev.first}
    cut = []
    for state in states:
        cut.append(_cut_off(dev, state, window, late=late))
        if state == "RUNNING":
            _age(dev, cut[-1])
    _refused_without_a_write(dev, capsys, scope, cut, dev.failed)
    before, clocks = dev.runs(), dev.plane.clocks()
    assert set(_follow_the_hints(dev, capsys, scope)) == set(cut)
    assert dev.plane.unsettled() == others
    own = (window[1] - window[0]).days
    failed_only = set(states) == {"RECONCILIATION_FAILED"}
    settled_by_the_longer = plain and "RECONCILIATION_FAILED" not in states
    assert _days_read(dev, before, 0 if plain else 5) == [
        *([] if failed_only else [own + 1]), *([] if settled_by_the_longer else [own])
    ]
    assert {key: value for key, value in dev.plane.clocks().items() if key in clocks} == clocks


@pytest.mark.parametrize("load", [1, 2], ids=["longer-window", "own-window"])
@pytest.mark.parametrize("state", ["RUNNING", "FAILED", "RECONCILIATION_FAILED"])
@pytest.mark.parametrize("kind", ["plain", "approved", "month"])
def test_a_recovery_cut_off_in_any_state_can_be_recovered(dev: Dev, capsys, kind, state, load) -> None:
    window, scope, late, first = {
        "plain": ((_at(0), _at(4)), "1-1", 1, 0),
        "approved": ((_at(5), _at(11)), "4-4", 6, 5),
        "month": ((_at(0), _at(31)), MONTH, 5, 0),
    }[kind]
    if kind == "month":
        _whole_month(dev, capsys)
    elif kind == "approved":
        _approved_step(dev, capsys, "53")
    others = {dev.failed, dev.last} if kind == "plain" else set()
    # A plain step only needs both rereads when a failed reconciliation is among them.
    states = ("RECONCILIATION_FAILED", "FAILED") if kind == "plain" else ("FAILED",)
    cut = [_cut_off(dev, before, window, late=late) for before in states]
    known, calls, main = {run for run, _ in dev.runs()}, itertools.count(1), backfill.main

    def new_orders_first(argv: Any) -> int:
        # An interrupted reread that found nothing new would not need an approval.
        if next(calls) == load:
            dev._order(late, number=99)
            if load == 1:
                dev._order((window[1] - _at(0)).days, number=99)  # only in the longer window
        return main(argv)

    with _reread_ends(dev, state, load=load), pytest.MonkeyPatch.context() as patch:
        patch.setattr(backfill, "main", new_orders_first)
        code, output = dev.operate("reread", capsys, scope, RECOVER_RUN_ID=",".join(cut))
    assert code == 1 and "failed; no later step was started" in output, output
    again = [run for run, status in dev.runs() if run not in known and status != "SUCCEEDED"]
    assert len(again) == 1
    if state == "RUNNING":
        _age(dev, again[0])
    _refused_without_a_write(dev, capsys, scope, [*cut, *again], dev.failed)
    before = dev.runs()
    assert set(_follow_the_hints(dev, capsys, scope)) == {*cut, *again}
    assert dev.plane.unsettled() == others
    days = (window[1] - window[0]).days
    # A first reread that finished is not repeated unless it left a new one to settle.
    exact = load == 2 and state == "RECONCILIATION_FAILED"
    assert _days_read(dev, before, first) == ([days] if exact else [days + 1, days])


def test_a_rejected_backfill_call_still_reports_section_6(dev: Dev, capsys) -> None:
    before = dev.runs()

    def rejected(_argv: Any) -> int:
        raise SystemExit(2)  # what argparse does for an argument it refuses

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backfill, "main", rejected)
        code, output = dev.operate("reread", capsys, "1-3")
    assert code == 1 and "step 1 failed; no later step was started" in output
    assert '"failure": "SystemExit: 2"' in output
    assert "SECTION6 after step 1 unsettled" in output and "SECTION6 diff step 1" in output
    assert "START step 2" not in output and dev.runs() == before


def test_a_cancelled_reread_that_projected_new_orders_needs_recovery(dev: Dev, capsys) -> None:
    assert dev.operate("reread", capsys, "1-2")[0] == 0
    with pytest.MonkeyPatch.context() as patch:
        def cancelled(*_args: Any) -> Any:
            raise KeyboardInterrupt

        patch.setattr(dev.plane.store, "reconcile", cancelled)
        code, output = dev.operate("reread", capsys, "3-3")
        assert code == 1 and "RESULT: CANCELLED" in output
    failed, status = dev.runs()[-1]
    assert status == "FAILED"
    runs = dev.runs()
    code, output = dev.operate("reread", capsys, "3-3")
    assert code == 1 and f"set RECOVER_RUN_ID to {failed}" in output
    assert dev.runs() == runs
    code, output = dev.operate("reread", capsys, "3-3", RECOVER_RUN_ID=failed)
    assert code == 0, output
    assert dev.plane.unsettled() == set()


def test_any_section_6_difference_fails_the_step(dev: Dev, capsys) -> None:
    load = dev.plane.runner._raw_loader.load

    def tampering(*args: Any) -> Any:
        dev.plane.sql("UPDATE core.transactions SET ingested_at = now() WHERE source_transaction_id = %s",
                      dev.ids[9])
        dev.plane.sql("UPDATE data_plane.ingestion_runs SET error_message = 'x' WHERE run_id = %s",
                      dev.failed)
        return load(*args)

    dev.plane.runner._raw_loader.load = tampering
    code, output = dev.operate("reread", capsys, "1-3")
    assert code == 1 and "step 1 failed; no later step was started" in output
    diff = json.loads(output.split("SECTION6 diff step 1 ", 1)[1].splitlines()[0])
    assert {name: entry["count"] for name, entry in diff.items()} == {
        "new_unsettled_runs": 0, "targets_still_unsettled": 0, "original_runs_changed": 1,
        "order_clocks_changed": 1, "approvals_changed": 0,
    }


def test_other_jobs_the_stop_tag_and_the_time_budget_hold_steps_back(dev: Dev, capsys) -> None:
    before = dev.runs()

    def held(message: str, code: int) -> None:
        actual, output = dev.operate("reread", capsys, "1-3")
        assert actual == code and message in output, output
        assert dev.runs() == before

    waiting = {"id": 2, "status": "pending"}
    dev.active = {"seed-dev-orders-daily.yml": [waiting, {"id": 3, "status": "completed"}]}
    held("PAUSED next_step=1 (the daily feed is waiting", 0)
    dev.active = {"seed-dev-orders-history-chunks.yml": [waiting]}
    held("other jobs are active", 1)
    dev.active, dev.tags = {}, [dev.driver.STOP_TAG]
    held("PAUSED next_step=1 (stop tag", 0)
    dev.tags = [f"{dev.driver.STOP_TAG}-old"]
    dev.monkeypatch.setattr(dev.driver, "BUDGET_SECONDS", 60)
    held("PAUSED next_step=1 (the next step would not end", 0)
    dev.monkeypatch.setattr(dev.driver, "BATCH_SIZE", 3)
    held("4 orders exceed one source batch of 3", 1)


# ------------------------------------------------------- inputs, output and workflow


@pytest.fixture
def isolated(driver, monkeypatch) -> Any:
    """Any connection attempt fails the test; the real pinned files are used."""
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("connected before the inputs were checked")

    for name in ("_connect", "_source", "_github", "_configure"):
        monkeypatch.setattr(driver, name, forbidden)
    monkeypatch.setattr(driver, "EVIDENCE_DIR", ROOT / driver.EVIDENCE_DIR)
    return driver


@pytest.mark.parametrize("operation", ["restore", "reread", "gate"])
def test_writes_are_refused_before_any_access_without_explicit_approval(
    isolated, monkeypatch, capsys, operation
) -> None:
    valid = APPROVAL | {
        "REQUESTED_OPERATION": "reread", "FROM_STEP": "1", "TO_STEP": "2",
        "CONFIRM": "WRITE-DEV-SIMULATED-ORDERS " + ("restore" if operation == "restore" else "reread 1-2"),
    }

    def output(**changes: str) -> str:
        code, text = invoke(isolated, monkeypatch, capsys, operation, valid | changes)
        assert code == 1
        return text

    for name in APPROVAL:
        assert f"missing approval inputs: {name}" in output(**{name: " "})
    assert "CONFIRM must be exactly" in output(CONFIRM="yes")
    assert "https URL" in output(SETTLEMENT_EVIDENCE="approved in chat")
    assert "timezone aware" in output(SETTLEMENT_APPROVED_AT="2026-01-01T10:00:00")
    assert "in the future" in output(SETTLEMENT_APPROVED_AT="2999-01-01T10:00:00Z")
    assert "other than its recorder" in output(SETTLEMENT_RECORDED_BY=" Approver ")
    if operation != "restore":
        assert "plan steps 1..58" in output(TO_STEP="59")
        assert "exactly one step" in output(RECOVER_RUN_ID=isolated.PROJECTED_RUN)
    # Complete inputs get past the check, to the first access.
    assert "connected before" in output()


def test_dev_code_that_cannot_recover_a_whole_month_is_refused_before_any_access(
    isolated, monkeypatch, capsys
) -> None:
    valid = APPROVAL | {"REQUESTED_OPERATION": "reread", "FROM_STEP": "33", "TO_STEP": "33",
                        "CONFIRM": "WRITE-DEV-SIMULATED-ORDERS reread 33-33"}

    def output(operation: str) -> str:
        code, text = invoke(isolated, monkeypatch, capsys, operation, valid)
        assert code == 1
        return text

    assert "connected before" in output("reread")
    build = backfill.build_parser

    def single() -> Any:
        parser = build()
        for action in parser._actions:
            if action.dest == "settle_run":
                action.__class__ = type(parser._option_string_actions["--start"])  # keeps the last
        return parser

    for operation in ("gate", "reread"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backfill, "build_parser", single)
            text = output(operation)
            assert "does not support a repeated --settle-run" in text and "connected" not in text
        with pytest.MonkeyPatch.context() as patch:
            patch.delattr(backfill, "MAX_SETTLEMENT_PARTITION_DAYS")
            text = output(operation)
            assert "does not support a 32-day settlement window" in text and "connected" not in text


def test_section_6_accepts_only_the_approvals_of_this_reread(driver) -> None:
    def state(*approvals: tuple[str, str]) -> Any:
        return driver.State(runs={}, settled=frozenset(), proven=frozenset(), originals={}, clocks={},
                            approvals={key: ("x",) for key in approvals})

    def changed(after: Any, *approved: str) -> list[Any]:
        return driver.differences(state(("a", "1")), after, approved=approved)["approvals_changed"]

    assert not changed(state(("a", "1"), ("a", "2"), ("b", "2")), "b", "a")
    assert changed(state(("a", "1"), ("a", "2")), "a", "b")
    assert changed(state(("a", "1"), ("a", "2"), ("b", "2"), ("c", "2")), "a", "b")
    assert changed(state(("a", "1"), ("a", "2")))
    assert changed(state(("a", "2")), "a")


def test_gate_refuses_while_any_other_order_job_is_active(isolated, monkeypatch, capsys) -> None:
    active: dict[str, list[dict[str, Any]]] = {}

    def github(path: str) -> Any:
        return [] if path.startswith("git/") else {"workflow_runs": active.get(path.split("/")[2], [])}

    monkeypatch.setattr(isolated, "_github", github)
    values = {"REQUESTED_OPERATION": "check"}
    own = isolated.OWN_WORKFLOW
    active[own] = [{"id": 1, "status": "in_progress"}]  # this very run
    assert invoke(isolated, monkeypatch, capsys, "gate", values)[0] == 0
    for workflow in (*isolated.GROUPED_LOADERS, *isolated.UNGROUPED_LOADERS, own):
        assert (ROOT / ".github/workflows" / workflow).is_file()
        active = {workflow: [{"id": 2, "status": "pending"}]}
        code, output = invoke(isolated, monkeypatch, capsys, "gate", values)
        assert code == 1 and workflow in output


def test_configuration_and_redaction(driver, monkeypatch) -> None:
    import os

    monkeypatch.setattr(os, "environ", dict(os.environ) | {
        "CLOUD_SQL_INSTANCE": "simulated:region:dev",
        "ODP_DATA_MONGO_URI": "mongodb+srv://seed:m0ngo%21@cluster.example.invalid/x",
    })
    driver._configure()
    assert os.environ["ODP_DATA_BATCH_SIZE"] == "20000"
    text = driver.redact(
        f"{os.environ['ODP_DATA_POSTGRES_DSN']} {RAW_DB_URL} {SECRET} "
        f"{os.environ['ODP_DATA_MONGO_URI']} m0ngo! mongodb://a:b@h/x step 1"
    )
    for secret in (SECRET, "SIMULATED%20p", "m0ngo", "cluster.example", "a:b"):
        assert secret not in text
    assert text.endswith("step 1")


def test_merging_registers_the_workflow_without_reaching_dev() -> None:
    added = {str(path.relative_to(ROOT)) for path in (DRIVER, WORKFLOW, Path(__file__))}
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        document = yaml.safe_load(path.read_text())
        push = (document[True] or {}).get("push") if isinstance(document[True], dict) else None
        if path == WORKFLOW or not push or "seed-dev-data-backfill" not in push.get("branches", []):
            continue
        assert push["paths"] and not added & set(push["paths"]), path.name

    text = WORKFLOW.read_text()
    document = yaml.safe_load(text)
    jobs = document["jobs"]
    on_push = [name for name, job in jobs.items() if "workflow_dispatch" not in job.get("if", "")
               and "needs" not in job]
    assert on_push == ["offline-check"]
    offline = json.dumps(jobs["offline-check"])
    assert not any(word in offline for word in ("environment", "secrets.", "vars.", "gcloud", "id-token"))
    assert document["permissions"] == {"contents": "read"}
    assert jobs["run"]["needs"] == "gate" and jobs["run"]["environment"] == "dev"
    daily = yaml.safe_load((WORKFLOW.parent / "seed-dev-orders-daily.yml").read_text())
    assert daily["concurrency"] == {"group": "seed-dev-orders-daily", "cancel-in-progress": False}
    assert jobs["run"]["concurrency"] == {
        "group": "${{ needs.gate.result == 'success' && 'seed-dev-orders-daily' || "
                 "format('seed-dev-orders-reread-skipped-{0}', github.run_id) }}",
        "cancel-in-progress": False,
    }
    assert "concurrency" not in jobs["gate"] and "concurrency" not in document
    inputs = document[True]["workflow_dispatch"]["inputs"]
    assert [name for name, value in inputs.items() if "default" in value] == ["operation"]
    assert inputs["operation"]["default"] == "check"
    assert "actor" not in text and jobs["run"]["env"]["ODP_DATA_BATCH_SIZE"] == "20000"


def test_reviewed_plan_uses_taipei_days_and_fits_the_limits(isolated) -> None:
    plan = isolated.load_plan()
    raw = json.loads((isolated.EVIDENCE_DIR / "reread-plan.json").read_text())
    assert len(plan) == 58 and len(isolated.missing_orders()) == 145
    assert [step.settles[0] for step in plan if step.kind == "approved_settlement"] == [
        isolated.PROJECTED_RUN, isolated.STRANDED_RUNS[3], isolated.STRANDED_RUNS[0],
        isolated.STRANDED_RUNS[1], isolated.STRANDED_RUNS[2],
    ]
    for step, source in zip(plan, raw["steps"], strict=False):
        assert 1 <= step.days <= 31 and source["estimated_rows"] <= isolated.BATCH_SIZE
        assert source["estimated_rows"] * isolated.SECONDS_PER_ROW < isolated.BUDGET_SECONDS
    for start, end in isolated.proof_days(plan[-1]):
        window = BackfillWindow(start, end, "x").with_orders_business_day_key()
        assert window.partition_key.endswith("@Asia/Taipei")
        assert end - start == timedelta(days=1)


def test_every_reviewed_step_plans_a_recovery_the_cli_accepts_or_refuses(isolated, monkeypatch) -> None:
    """Each step of the real plan against the recorded dev runs, cut off once or twice."""
    recorded = json.loads((isolated.EVIDENCE_DIR / "dev-orders-runs.json").read_text())["runs"]
    started = datetime(2026, 11, 1, tzinfo=UTC)

    def row(status: str, key: str, window: tuple[Any, Any]) -> dict[str, Any]:
        return dict(zip(
            ("status", "partition_key", "window_start", "window_end", "started_at", "needs_approval"),
            (status, key, *window, started, status != "SUCCEEDED"), strict=True,
        ))

    plan = isolated.load_plan()
    own_window = {step.settles[0]: (step.start, step.end) for step in plan
                  if step.kind == "approved_settlement"}
    runs = {
        run["run_id"] or f"unknown-{number}": row(
            run["status"], run["partition_key"],
            own_window.get(run["run_id"], (_at(0), _at(0, 1))) if run["recorded_window"] else (None, None),
        ) for number, run in enumerate(recorded)
    }
    for name, value in APPROVAL.items():
        monkeypatch.setenv(name, value)

    def outcome(step: Any, cuts: int, status: str = "RUNNING") -> list[int] | str:
        window = isolated.windows_of(step)[0]
        cut = {f"cut-{number}": row(status, "x", window) for number in range(cuts)}
        state = isolated.State(runs=runs | cut, settled=frozenset(), proven=frozenset(),
                               originals={}, clocks={}, approvals={})
        assert isolated.cut_off(step, state) == list(cut)
        monkeypatch.setenv("RECOVER_RUN_ID", ",".join(cut))
        try:
            writes = isolated.writes_for(step, state)
        except isolated.Refused as exc:
            return str(exc)
        for write in writes:
            args = backfill.build_parser().parse_args(write.argv())
            windows = backfill._windows(
                backfill._instant(args.start), backfill._instant(args.end),
                partition_days=args.partition_days, max_partitions=args.max_partitions,
                max_partition_days=(
                    backfill.MAX_SETTLEMENT_PARTITION_DAYS if write.settle else backfill.MAX_PARTITION_DAYS
                ),
            )
            assert windows[0].start == write.start and windows[-1].end == write.end
            assert not write.settle or len(windows) == 1
        return [(write.end - write.start).days for write in writes]

    refused = {}
    for step in plan:
        assert outcome(step, 0) == [step.days]
        once, twice = outcome(step, 1), outcome(step, 2)
        refused |= {(step.number, cuts): result for cuts, result in ((1, once), (2, twice))
                    if isinstance(result, str)}
        if step.kind == "approved_settlement" and step.number != 33:
            assert once == twice == [step.days + 1, step.days] and max(once) <= isolated.MAX_WINDOW_DAYS
        elif step.kind == "reread":
            assert once == [step.days] and twice == [step.days + 1]
        else:
            assert step.number == 33 or once == twice == [1]  # the day proofs
        exact = outcome(step, 1, "RECONCILIATION_FAILED"), outcome(step, 2, "RECONCILIATION_FAILED")
        assert exact[0] == exact[1] == [step.days if step.number != 58 else 1]
    assert not refused
    assert [step.number for step in plan if step.whole_month] == [33]
    month = plan[32]
    assert (month.start, month.end) == (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
    assert month.settles == ("9903ec60-76d5-464c-a939-b1ea1b45dd3b",)
    assert outcome(month, 1) == outcome(month, 2) == [32, 31]
    assert outcome(month, 1, "RECONCILIATION_FAILED") == [31]
    # One day more than a month would need a 33-day window, which nothing may read.
    longer = replace(month, end=month.end + timedelta(days=1))
    assert "33-day window" in outcome(longer, 1) and "allows 32" in outcome(longer, 1)
