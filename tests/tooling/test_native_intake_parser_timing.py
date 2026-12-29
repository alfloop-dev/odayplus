"""Probe contract tests; PG controls use only their own throwaway database.

Product comparison nodes remain the existing admission/HTTP tests, not these
controls. Run live controls with INTAKE_TEST_DATABASE_URL on isolated PG16.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.native_intake_parser_timing import (
    TimingProbe,
    error_category,
    wait_observation,
)

ROOT = Path(__file__).resolve().parents[2]


def query(start=20, end=30, samples=()):
    return {"execute_start_ms": start, "execute_end_ms": end, "_samples": list(samples)}


def sample(start, end, category):
    return {"start_ms": start, "end_ms": end, "category": category}


@pytest.mark.parametrize("samples,status,known", [
    ([], "unknown", 0),
    ([sample(21, 22, "unknown")], "unknown", 0),
    ([sample(21, 22, "no_wait_observed")], "sampled_no_lock", 1),
    ([sample(21, 22, "Lock")], "sampled_lock", 1),
    ([sample(21, 22, "no_wait_observed"), sample(23, 24, "unknown")], "unknown", 1),
    ([sample(1, 19, "Lock"), sample(29, 31, "Lock")], "unknown", 0),
])
def test_waits_require_contained_execution_interval(samples, status, known):
    observed = wait_observation(query(samples=samples))
    assert observed["status"] == status
    assert observed["known_samples"] == known
    assert "wait_ms" not in observed  # no interpolation into a zero/duration claim


def test_sampler_matches_backend_not_application_label_or_neighboring_operation():
    probe = TimingProbe()
    first, second = query(0, 10000), query(0, 10000)
    probe.pending = {(1, 1): (111, first), (2, 1): (222, second)}

    class Connection:
        def execute(self, statement, parameters):
            assert set(parameters[0]) == {111, 222}
            return SimpleNamespace(fetchall=lambda: [(222, "active", "Lock")])
    probe.sample(Connection())
    assert wait_observation(first)["status"] == "unknown"  # missing backend, not zero
    assert wait_observation(second)["status"] == "sampled_lock"


def test_failure_is_redacted_and_unknown():
    probe = TimingProbe(sampler="fail")
    observed = query(0, 10000)
    probe.pending = {(1, 1): (111, observed)}
    probe.sample(None)
    assert wait_observation(observed)["status"] == "unknown"
    text = json.dumps(probe.monitor)
    assert "synthetic sampling failure" not in text
    assert probe.monitor["errors"] == [{"class": "RuntimeError", "sqlstate": None}]


def test_execute_forwards_exact_arguments_result_and_exception(monkeypatch):
    # Deterministic clock separates artificial delay from real execute and
    # instrumentation, without ever patching a product clock or budget.
    clock = [0.0]
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    probe = TimingProbe(delay_ms=4, sampler="off")
    probe.phase = "call"
    connection = SimpleNamespace(info=SimpleNamespace(backend_pid=456))
    # SimpleNamespace is unhashable, like an incompatible fake, so use a real
    # identity-bearing connection-shaped object for the observer's alias table.
    connection = type("Connection", (), {"info": connection.info})()
    cursor = SimpleNamespace(connection=connection)
    statement, params, result = object(), ("secret-parameter",), object()
    caught = RuntimeError("secret-exception")

    def execute(actual_cursor, actual_statement, actual_params, *, prepare):
        assert actual_cursor is cursor and actual_statement is statement
        assert actual_params is params and prepare is False
        clock[0] += .006
        return result

    with probe.observe("parser_admit") as operation:
        assert probe.execute(execute, cursor, statement, params, prepare=False) is result
        def fail(*args, **kwargs):
            raise caught
        with pytest.raises(RuntimeError) as error:
            probe.execute(fail, cursor, statement)
        assert error.value is caught
    probe.phase = "setup"
    with probe.observe("http") as setup:
        assert probe.execute(execute, cursor, statement, params, prepare=False) is result
    assert setup["queries"][0]["injected_ms"] == 0
    probe.close()
    receipt = probe.receipt()
    observed = operation["queries"][0]
    assert observed["injected_ms"] == pytest.approx(4)
    assert observed["execute_ms"] == pytest.approx(6)
    assert observed["injection_end_ms"] <= observed["execute_start_ms"]
    assert observed["wait"]["status"] == "unknown"
    assert operation["sql_count"] == 2
    assert "secret" not in json.dumps(receipt)


def test_closed_connection_keeps_product_error_and_receipt():
    class Info:
        @property
        def backend_pid(self):
            raise RuntimeError("secret-probe-lookup")
    connection = type("Connection", (), {"info": Info()})()
    caught = RuntimeError("secret-closed")

    def execute(*args, **kwargs):
        raise caught
    probe = TimingProbe(sampler="off")
    with probe.observe("parser_admit"), pytest.raises(RuntimeError) as error:
        probe.execute(execute, SimpleNamespace(connection=connection), "SELECT 1")
    assert error.value is caught
    assert not probe.pending
    probe.close()
    receipt = probe.receipt()
    observed = receipt["operations"][0]["queries"][0]
    assert observed["wait"]["status"] == "unknown"
    assert observed["error"] == {"class": "RuntimeError", "sqlstate": None}
    assert "secret" not in json.dumps(receipt)


def test_setup_is_observed_without_injection_and_stages_are_inclusive():
    probe = TimingProbe(delay_ms=100, sampler="off")
    class Owner:
        def read(self):
            return 42
    perform = Owner.read
    probe.wrap_stage(Owner, "read")
    with probe.observe("parser_admit") as operation:
        assert Owner().read() == 42
    probe.close()
    assert Owner.read is perform
    assert operation["phase"] == "setup"
    assert operation["stages"][0]["name"] == "Owner.read"
    assert operation["stages"][0]["root_remaining_end_ms"] is None


def test_context_does_not_attribute_unrelated_thread():
    probe = TimingProbe(sampler="off")
    seen = []
    with probe.observe("parser_admit"):
        thread = threading.Thread(target=lambda: seen.append(probe.operation.get()))
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert seen == [None]


def test_import_is_inert_without_explicit_pytest_plugin():
    result = subprocess.run([sys.executable, "-c", """
import sys
from psycopg import Cursor
original = Cursor.execute
import tests.support.native_intake_parser_timing
assert Cursor.execute is original
assert 'modules.listing.application.native_intake_parser' not in sys.modules
"""], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_explicit_plugin_records_exit_and_setup_error_without_raw_data(tmp_path):
    source = tmp_path / "test_probe.py"
    source.write_text('''
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
@pytest.fixture
def broken():
    raise RuntimeError("secret-setup")
def test_setup_error(broken):
    pass
def test_http():
    app = FastAPI()
    @app.get("/secret-resource")
    def entry():
        return {"secret-body": "secret-value"}
    assert TestClient(app).get("/secret-resource").status_code == 200
def test_failure():
    assert False, "secret-assertion"
''')
    output = tmp_path / "probe.jsonl"
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
        "-p", "tests.support.native_intake_parser_timing", "--parser-timing-sampler=off",
        "--parser-timing-output=" + str(output), str(source)], cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stdout + result.stderr
    text = output.read_text()
    assert "secret" not in text
    records = [json.loads(line) for line in text.splitlines()]
    session = records[-1]
    assert session["exitstatus"] == 1
    assert session["phase_counts"]["setup:failed"] == 1
    assert session["phase_counts"]["call:failed"] == 1
    assert session["phase_counts"]["call:passed"] == 1
    operations = [op for row in records if row["type"] == "test" for op in row["operations"]]
    assert [op["http_status"] for op in operations] == [200]


@pytest.mark.requires_live_env
@pytest.mark.parametrize("mode", ["no_lock", "lock", "sampling_failure"])
def test_pg16_wait_controls(intake_blank_db, monkeypatch, mode):
    from psycopg.errors import LockNotAvailable, QueryCanceled

    database = intake_blank_db
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    with database.connect() as connection:
        version = int(connection.execute("SHOW server_version_num").fetchone()[0])
        assert 160000 <= version < 170000
        connection.execute("CREATE TABLE probe (id integer PRIMARY KEY, value integer)")
        connection.execute("INSERT INTO probe VALUES (1, 0)")
    probe = TimingProbe(delay_ms=2, sample_ms=2,
        sampler="fail" if mode == "sampling_failure" else "live")
    probe.phase = "call"
    probe.install()
    try:
        with database.connect(autocommit=False) as blocker, database.connect(autocommit=False) as actor:
            actor.execute("SET LOCAL statement_timeout='180ms'")
            actor.execute("SET LOCAL lock_timeout='180ms'")
            if mode == "lock":
                blocker.execute("SELECT * FROM probe WHERE id=1 FOR UPDATE")
            with probe.observe("parser_admit") as operation:
                if mode == "lock":
                    with pytest.raises((LockNotAvailable, QueryCanceled)) as caught:
                        actor.execute("UPDATE probe SET value=1 WHERE id=1")
                    assert caught.value.sqlstate in {"55P03", "57014"}
                    actor.rollback()
                else:
                    actor.execute("SELECT pg_sleep(.080)")
            with database.connect() as verifier:
                assert verifier.execute("SELECT value FROM probe WHERE id=1").fetchone() == (0,)
    finally:
        probe.close()
    receipt = probe.receipt()
    assert receipt["sampler"]["stopped"]
    observed = operation["queries"][0]
    if mode == "sampling_failure":
        assert observed["wait"]["status"] == "unknown"
        assert receipt["sampler"]["errors"]
    else:
        assert observed["wait"]["status"] == ("sampled_lock" if mode == "lock" else "sampled_no_lock")
        assert not receipt["sampler"]["errors"]
    assert observed["execute_ms"] >= (100 if mode == "lock" else 60)
    assert observed["injected_ms"] >= 2
    assert observed["execute_start_ms"] >= observed["injection_end_ms"]


def test_original_root_budget_is_observed_not_replaced():
    from modules.listing.application.native_intake_parser_prerequisites import (
        NativeParserCommandBudget,
    )

    class Source:
        engine = None
        calls = 0

        def _clock(self):
            return datetime.now(UTC)

        def _admission_budget(self, deadline):
            self.calls += 1
    source = Source()
    probe = TimingProbe(sampler="off")
    probe.install()
    try:
        with probe.observe("parser_admit") as operation:
            before = NativeParserCommandBudget(source)
            original = before.deadline, before._monotonic_deadline
            before()
            before()
            assert (before.deadline, before._monotonic_deadline) == original
            assert source.calls == 2
    finally:
        probe.close()
    budget = probe.receipt()["operations"][0]["budgets"][0]
    # Bounded by the constructor's own interval, so a preempted host cannot fail it.
    assert (budget["init_start_ms"] + 750 <= budget["initial_monotonic_deadline_ms"] + .001
        and budget["initial_monotonic_deadline_ms"] <= budget["init_end_ms"] + 750.001)
    assert budget["initial_monotonic_deadline_ms"] == budget["monotonic_deadline_ms"]
    assert budget["sql_deadline_shortened_ms"] == 0
    assert operation["root_remaining_end_ms"] <= 750


def test_stuck_sampler_cannot_emit_successful_observation():
    probe = TimingProbe(sampler="off")
    probe.monitor["stopped"] = False
    with pytest.raises(RuntimeError, match="observation unknown"):
        probe.receipt()


def test_error_category_does_not_emit_arbitrary_sqlstate():
    error = RuntimeError("secret")
    error.sqlstate = "secret-connection"
    assert error_category(error) == {"class": "RuntimeError", "sqlstate": None}
