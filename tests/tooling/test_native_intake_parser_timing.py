"""Probe contract tests; PG controls use only their own throwaway database.

Product comparison nodes remain the existing admission/HTTP tests, not these
controls. Run live controls with INTAKE_TEST_DATABASE_URL on isolated PG16.
"""
from __future__ import annotations

import contextvars
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.native_intake_parser_timing import (
    TimingProbe,
    connection_source,
    error_category,
    wait_observation,
)

ROOT = Path(__file__).resolve().parents[2]


def make_info(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=100):
    return SimpleNamespace(hostaddr=host, host=host, port=port, dbname=dbname, backend_pid=backend_pid)


def make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=100):
    return type("Connection", (), {"info": make_info(host, port, dbname, backend_pid)})()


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
    source = (("127.0.0.1", 5432), "app_db")
    probe.pending = {1: (source, 111, first), 2: (source, 222, second)}

    class Connection:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            assert "datname" in statement
            assert set(parameters[0]) == {111, 222}
            return SimpleNamespace(fetchall=lambda: [(222, "app_db", "active", "Lock")])
    probe.sample(Connection())
    assert wait_observation(first)["status"] == "unknown"  # missing backend, not zero
    assert wait_observation(second)["status"] == "sampled_lock"


def test_failure_is_redacted_and_unknown():
    probe = TimingProbe(sampler="fail")
    observed = query(0, 10000)
    probe.pending = {1: ((("127.0.0.1", 5432), "app_db"), 111, observed)}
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

    with probe.observe("parser_admit"):
        assert probe.execute(execute, cursor, statement, params, prepare=False) is result
        def fail(*args, **kwargs):
            raise caught
        with pytest.raises(RuntimeError) as error:
            probe.execute(fail, cursor, statement)
        assert error.value is caught
    probe.phase = "setup"
    with probe.observe("http"):
        assert probe.execute(execute, cursor, statement, params, prepare=False) is result
    probe.close()
    receipt = probe.receipt()
    operation, setup = receipt["operations"]
    assert setup["queries"][0]["injected_ms"] == 0
    observed = operation["queries"][0]
    assert observed["injected_ms"] == pytest.approx(4)
    assert observed["execute_ms"] == pytest.approx(6)
    assert observed["injection_end_ms"] <= observed["execute_start_ms"]
    assert observed["wait"]["status"] == "unknown"
    assert operation["sql_count"] == 2
    assert "secret" not in json.dumps(receipt)


@pytest.mark.parametrize("delay_ms,phase,injects", [
    (0, "call", False), (4, "setup", False), (4, "teardown", False), (4, "call", True)])
def test_only_performed_injection_counts_as_injected(monkeypatch, delay_ms, phase, injects):
    # Every clock read is followed by a 7ms scheduling gap, as on a preempted host.
    clock, sleeps = [0.0], []

    def monotonic():
        clock[0] += .007
        return clock[0]

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", monotonic)
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.sleep", sleep)
    probe = TimingProbe(delay_ms=delay_ms, sampler="off")
    probe.phase = phase
    connection = type("Connection", (), {"info": SimpleNamespace(backend_pid=1)})()

    def execute(*args):
        clock[0] += .050
    with probe.observe("parser_admit"):
        probe.execute(execute, SimpleNamespace(connection=connection), "SELECT 1")
    probe.close()
    operation = probe.receipt()["operations"][0]
    observed = operation["queries"][0]
    assert sleeps == ([.004] if injects else [])
    assert observed["execute_ms"] == pytest.approx(57)
    if injects:
        assert observed["injected_ms"] == pytest.approx(11)  # the delay plus its own overshoot
    else:
        assert observed["injected_ms"] == operation["injected_ms"] == 0
        assert observed["injection_start_ms"] is observed["injection_end_ms"] is None
    # No gap is lost: whatever is neither injected nor execute is observer time.
    assert observed["observer_ms"] >= 14
    assert observed["injected_ms"] + observed["execute_ms"] + observed["observer_ms"] == pytest.approx(
        observed["end_ms"] - observed["start_ms"])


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
"""], cwd=ROOT, capture_output=True, text=True, timeout=300)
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
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "--rootdir=" + str(tmp_path),
        "-p", "tests.support.native_intake_parser_timing", "--parser-timing-sampler=off",
        "--parser-timing-output=" + str(output), str(source)], cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=300)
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
            with probe.observe("parser_admit"):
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
    observed = receipt["operations"][0]["queries"][0]
    if mode == "sampling_failure":
        assert observed["wait"]["status"] == "unknown"
        assert receipt["sampler"]["errors"]
    else:
        assert observed["wait"]["status"] == ("sampled_lock" if mode == "lock" else "sampled_no_lock")
        assert not receipt["sampler"]["errors"]
    assert observed["execute_ms"] >= (100 if mode == "lock" else 60)
    assert observed["injected_ms"] >= 2
    assert observed["execute_start_ms"] >= observed["injection_end_ms"]


@pytest.mark.requires_live_env
def test_pg16_idle_in_transaction_and_overlap_remain_unknown(intake_blank_db, monkeypatch):
    database = intake_blank_db
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    probe.install()
    try:
        with database.connect(autocommit=False) as actor, database.connect(autocommit=True) as sampler:
            assert connection_source(actor) is not None
            assert connection_source(sampler) is not None
            assert connection_source(actor)[0] == connection_source(sampler)[0]
            actor.execute("BEGIN")
            actor.execute("SELECT 1").fetchone()
            with probe.observe("parser_admit"):
                def idle_pause(*args, **kwargs):
                    for _ in range(5):
                        probe.sample(sampler)
                        time.sleep(0.01)
                probe.execute(idle_pause, SimpleNamespace(connection=actor), "SELECT 1")
            actor.rollback()

            # Overlapping executes on the same real PG16 backend PID remain unknown.
            barrier = threading.Barrier(2)

            def overlap_worker(sample_now):
                with probe.observe("parser_admit"):
                    def hold(*args, **kwargs):
                        barrier.wait(timeout=5)
                        if sample_now:
                            probe.sample(sampler)
                        time.sleep(0.02)
                    probe.execute(hold, SimpleNamespace(connection=actor), "SELECT 1")

            t1 = threading.Thread(target=overlap_worker, args=(True,))
            t2 = threading.Thread(target=overlap_worker, args=(False,))
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            assert not t1.is_alive() and not t2.is_alive()
    finally:
        probe.close()
    receipt = probe.receipt()
    assert receipt["sampler"]["stopped"]
    assert not receipt["sampler"]["errors"]
    statuses = [op["queries"][0]["wait"]["status"] for op in receipt["operations"]]
    assert statuses == ["unknown", "unknown", "unknown"]


@pytest.mark.requires_live_env
def test_pg16_baseline_admission_deadline_expiry_persisted_unchanged(tmp_path):
    dsn = os.environ.get("INTAKE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("INTAKE_TEST_DATABASE_URL is not set")
    source = tmp_path / "test_baseline_expiry_rollback.py"
    source.write_text('''
import pytest
from modules.listing.application.native_intake_parser_policy import (
    JOB_TYPE,
    SIGNING_KEY_ENV,
    NativeParserConflict,
)
from tests.conftest import (
    intake_db as intake_db,
)
from tests.conftest import (
    intake_pg_server as intake_pg_server,
)
from tests.integration.test_native_intake_parser_admission_postgresql import (
    admit,
    authority as authority,
    canonical_graph as canonical_graph,
    identity_case as identity_case,
    intake_blank_db as intake_blank_db,
    native_api as native_api,
    parser_admission_case as parser_admission_case,
    parser_realm as parser_realm,
    persisted,
    source_policy_case as source_policy_case,
    start_case as start_case,
)

def test_baseline_deadline_expiry_keeps_persisted_unchanged(parser_admission_case, monkeypatch):
    case = parser_admission_case
    owner = case[0]
    original = persisted(case)
    reached = []
    enqueue = owner.queue.enqueue

    def revoke(*args, **kwargs):
        value = enqueue(*args, **kwargs)
        if args and args[0].job_type == JOB_TYPE:
            reached.append("key_after_enqueue")
            monkeypatch.delenv(SIGNING_KEY_ENV)
        return value

    monkeypatch.setattr(owner.queue, "enqueue", revoke)
    try:
        with pytest.raises(NativeParserConflict, match="^NATIVE_PARSER_ROOT_DEADLINE_EXPIRED$"):
            admit(case)
    finally:
        assert persisted(case) == original
    assert reached == []
''')
    output = tmp_path / "baseline_expiry.jsonl"
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
            "-c", str(ROOT / "pyproject.toml"), "--rootdir=" + str(tmp_path),
            "-p", "tests.support.native_intake_parser_timing",
            "--parser-timing-output=" + str(output),
            "--parser-timing-delay-ms=6",
            "--parser-timing-sampler=live",
            str(source),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "INTAKE_TEST_DATABASE_URL": dsn},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = output.read_text(encoding="utf-8")
    assert "secret" not in text
    records = [json.loads(line) for line in text.splitlines()]
    tests = [row for row in records if row["type"] == "test"]
    assert len(tests) == 1
    assert tests[0]["sampler"]["stopped"] is True
    assert not tests[0]["sampler"]["errors"]
    admits = [op for op in tests[0]["operations"] if op["kind"] == "parser_admit" and op["phase"] == "call"]
    assert len(admits) == 1
    admit_op = admits[0]
    assert admit_op["parser_enqueue_completed"] is False
    assert admit_op["error"] == {"class": "NativeParserConflict", "sqlstate": None}
    budget = admit_op["budgets"][0]
    assert budget["initial_monotonic_deadline_ms"] == budget["monotonic_deadline_ms"]
    assert budget["sql_deadline_shortened_ms"] == 0
    assert (budget["init_start_ms"] + 750 <= budget["initial_monotonic_deadline_ms"] + 0.001
        and budget["initial_monotonic_deadline_ms"] <= budget["init_end_ms"] + 750.001)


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


@pytest.mark.parametrize("late_failure", [False, True])
@pytest.mark.parametrize("stuck", [False, True])
def test_late_sampler_makes_waits_unknown_and_cannot_change_receipt(stuck, late_failure):
    probe = TimingProbe()
    probe.stop_timeout = .05 if stuck else 30
    entered, release = threading.Event(), threading.Event()
    connection = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=7)

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def __init__(self, late):
            self.late = late

        def execute(self, statement, parameters):
            if self.late:
                entered.set()
                assert release.wait(30)
                if late_failure:
                    raise RuntimeError("secret-late-failure")
            return SimpleNamespace(fetchall=lambda: [(7, "app_db", "active", "Lock")])

    def execute(*args):
        probe.sample(Sampler(late=False))
        probe.thread = threading.Thread(target=probe.sample, args=(Sampler(late=True),), daemon=True)
        probe.thread.start()
        assert entered.wait(30)
        if not stuck:
            release.set()
            probe.thread.join(30)
        return "result"
    try:
        with probe.observe("parser_admit"):
            assert probe.execute(execute, SimpleNamespace(connection=connection), "SELECT 1") == "result"
        probe.close()
        receipt = probe.receipt()
        before = json.dumps(receipt)
        observed = receipt["operations"][0]["queries"][0]
        assert receipt["sampler"]["stopped"] is not stuck
        assert observed["execute_ms"] > 0 and receipt["operations"][0]["sql_count"] == 1
        if stuck:
            assert receipt["sampler"]["errors"] == [{"class": "SamplerStopTimeout", "sqlstate": None}]
            assert observed["wait"] == {"status": "unknown", "samples": 1, "known_samples": 0,
                "categories": {}, "unknown_samples": 1, "lock_wait_ms": None}
        else:
            # One contained Lock sample is evidence even when another sample failed.
            assert observed["wait"]["status"] == "sampled_lock"
            assert observed["wait"]["unknown_samples"] == int(late_failure)
            assert observed["wait"]["samples"] == 2
    finally:
        release.set()
        probe.thread.join(30)
    assert not probe.thread.is_alive()
    probe.close()  # a later cleanup must not upgrade the sealed observation either
    assert json.dumps(receipt) == json.dumps(probe.receipt()) == before
    assert "secret" not in before
    assert "app_db" not in before and "127.0.0.1" not in before and "5432" not in before


def test_interrupted_injection_keeps_an_incomplete_receipt(monkeypatch):
    # pytest.fail() and signal timeouts raise BaseException inside the delay.
    def interrupt(seconds):
        pytest.fail("secret-interruption")
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.sleep", interrupt)
    probe = TimingProbe(delay_ms=4, sampler="off")
    probe.phase = "call"
    with pytest.raises(pytest.fail.Exception), probe.observe("parser_admit"):
        probe.execute(None, SimpleNamespace(connection=object()), "SELECT 1")
    probe.close()
    operation = probe.receipt()["operations"][0]
    assert (operation["sql_count"], operation["incomplete_sql_count"]) == (0, 1)
    assert operation["error"] == {"class": "Failed", "sqlstate": None}
    assert operation["queries"][0]["wait"]["status"] == "unknown"
    assert "secret" not in json.dumps(operation)


def test_stuck_sampler_preserves_pytest_outcomes_and_timing(tmp_path):
    # Real plugin, real pytest session: only the sampling call is made to hang.
    (tmp_path / "conftest.py").write_text('''
import threading
from tests.support.native_intake_parser_timing import TimingProbe
TimingProbe.stop_timeout = .05
TimingProbe.sample = lambda self, connection: threading.Event().wait()
''')
    source = tmp_path / "test_stuck.py"
    source.write_text('''
import time
from types import SimpleNamespace
import pytest
@pytest.fixture
def probe(request):
    return request.config.pluginmanager.get_plugin("parser-timing-receipts").probe
@pytest.fixture
def broken():
    raise RuntimeError("secret-setup")
def run(probe):
    while not probe.thread.is_alive():
        time.sleep(.001)
    time.sleep(.05)
    connection = type("Connection", (), {"info": SimpleNamespace(backend_pid=1)})()
    with probe.observe("parser_admit"):
        probe.execute(lambda *a: None, SimpleNamespace(connection=connection), "secret-sql")
def test_passes(probe):
    run(probe)
def test_fails(probe):
    run(probe)
    assert False, "secret-assertion"
def test_setup_error(broken):
    pass
''')
    output = tmp_path / "probe.jsonl"
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "--rootdir=" + str(tmp_path),
        "-p", "tests.support.native_intake_parser_timing", "--parser-timing-sampler=fail",
        "--parser-timing-sample-ms=1", "--parser-timing-output=" + str(output), str(source)], cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=300)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "INTERNALERROR" not in result.stdout + result.stderr
    assert "1 failed, 1 passed, 1 error" in result.stdout
    text = output.read_text()
    assert "secret" not in text
    records = [json.loads(line) for line in text.splitlines()]
    assert records[-1]["exitstatus"] == 1
    assert records[-1]["phase_counts"] == {"setup:passed": 2, "call:passed": 1, "teardown:passed": 3,
        "call:failed": 1, "setup:failed": 1}
    tests = [row for row in records if row["type"] == "test"]
    assert len(tests) == 3
    for row in tests[:2]:
        assert not row["sampler"]["stopped"]
        assert {"class": "SamplerStopTimeout", "sqlstate": None} in row["sampler"]["errors"]
        [operation] = row["operations"]
        assert operation["sql_count"] == 1 and operation["queries"][0]["execute_ms"] >= 0
        assert operation["queries"][0]["wait"]["status"] == "unknown"


def test_error_category_does_not_emit_arbitrary_sqlstate():
    error = RuntimeError("secret")
    error.sqlstate = "secret-connection"
    assert error_category(error) == {"class": "RuntimeError", "sqlstate": None}


def test_error_category_survives_raising_sqlstate_property():
    class BadSqlState(RuntimeError):
        @property
        def sqlstate(self):
            raise RuntimeError("secret-sqlstate-boom")

    assert error_category(BadSqlState("secret")) == {"class": "BadSqlState", "sqlstate": None}


def test_concurrent_observe_and_execute_allocate_unique_ids_and_keys():
    class CheckedList(list):
        def __init__(self, lock):
            super().__init__()
            self.lock = lock
            self.locked_states = []

        def append(self, item):
            self.locked_states.append(self.lock.locked())
            super().append(item)

    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    ops_list = CheckedList(probe.lock)
    probe.operations = ops_list
    conn_a = make_connection(backend_pid=11)
    conn_b = make_connection(backend_pid=22)
    start_barrier = threading.Barrier(2)
    exec_barrier = threading.Barrier(2)

    class Sampler:
        info = make_info(dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            return SimpleNamespace(fetchall=lambda: [
                (11, "app_db", "active", "Lock"),
                (22, "app_db", "active", None),
            ])

    def worker(conn, sample_now):
        start_barrier.wait(timeout=5)
        with probe.observe("parser_admit"):
            def perform(*args, **kwargs):
                exec_barrier.wait(timeout=5)
                if sample_now:
                    probe.sample(Sampler())
                time.sleep(0.02)
            probe.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")

    t1 = threading.Thread(target=worker, args=(conn_a, True))
    t2 = threading.Thread(target=worker, args=(conn_b, False))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    assert ops_list.locked_states == [True, True]
    assert not probe.pending
    probe.close()
    receipt = probe.receipt()
    op_ids = sorted(op["id"] for op in receipt["operations"])
    assert op_ids == [1, 2]
    by_conn = {op["queries"][0]["connection"]: op["queries"][0]["wait"]["status"] for op in receipt["operations"]}
    assert set(by_conn.values()) == {"sampled_lock", "sampled_no_lock"}

    # Two concurrent threads sharing one operation via ContextVar copy must also
    # allocate distinct query IDs and pending keys under the lock without overwriting.
    probe2 = TimingProbe(sampler="off")
    probe2.phase = "call"
    with probe2.observe("parser_admit") as shared_op:
        q_list = CheckedList(probe2.lock)
        shared_op["queries"] = q_list
        ctx1 = contextvars.copy_context()
        ctx2 = contextvars.copy_context()
        q_start = threading.Barrier(2)
        q_barrier = threading.Barrier(2)

        def shared_worker(conn):
            q_start.wait(timeout=5)
            def perform(*args, **kwargs):
                q_barrier.wait(timeout=5)
            probe2.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")

        s1 = threading.Thread(target=ctx1.run, args=(shared_worker, conn_a))
        s2 = threading.Thread(target=ctx2.run, args=(shared_worker, conn_b))
        s1.start()
        s2.start()
        s1.join(timeout=5)
        s2.join(timeout=5)
        assert not s1.is_alive() and not s2.is_alive()
    assert q_list.locked_states == [True, True]
    assert not probe2.pending
    probe2.close()
    q_ids = sorted(q["id"] for q in probe2.receipt()["operations"][0]["queries"])
    assert q_ids == [1, 2]


@pytest.mark.parametrize("state,event,expected", [
    ("idle", "Client", "unknown"),
    ("idle in transaction", "Client", "unknown"),
    ("idle in transaction (aborted)", "Client", "unknown"),
    ("idle", None, "unknown"),
    ("idle in transaction", "Lock", "unknown"),
    ("fastpath function call", "Client", "unknown"),
    ("active", None, "sampled_no_lock"),
    ("active", "Lock", "sampled_lock"),
])
def test_only_active_backends_are_classified(state, event, expected):
    probe = TimingProbe(sampler="live")
    source = (("127.0.0.1", 5432), "app_db")
    q = query(0, 10000)
    probe.pending = {1: (source, 101, q)}

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            assert parameters[0] == [101]
            return SimpleNamespace(fetchall=lambda: [(101, "app_db", state, event)])

    probe.sample(Sampler())
    assert wait_observation(q)["status"] == expected


def test_duplicate_pg_stat_activity_rows_remain_unknown():
    probe = TimingProbe(sampler="live")
    source = (("127.0.0.1", 5432), "app_db")
    q = query(0, 10000)
    probe.pending = {1: (source, 101, q)}

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            return SimpleNamespace(fetchall=lambda: [
                (101, "app_db", "active", "Lock"),
                (101, "app_db", "active", None),
            ])

    probe.sample(Sampler())
    assert wait_observation(q)["status"] == "unknown"


def test_overlapping_executes_on_same_backend_pid_remain_unknown():
    # Case 1: Simultaneous overlap when sample() runs.
    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    conn = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=77)
    barrier = threading.Barrier(2)

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            pytest.fail("Sampler must not query an ambiguous overlapping PID")

    def run_op(take_sample):
        with probe.observe("parser_admit"):
            def perform(*args, **kwargs):
                barrier.wait(timeout=5)
                if take_sample:
                    probe.sample(Sampler())
                time.sleep(0.02)
            probe.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")

    t1 = threading.Thread(target=run_op, args=(True,))
    t2 = threading.Thread(target=run_op, args=(False,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    probe.close()
    receipt = probe.receipt()
    assert [op["queries"][0]["wait"]["status"] for op in receipt["operations"]] == ["unknown", "unknown"]

    # Case 2: Staggered overlap where query B starts after sample() snapshots pending
    # and before sample() finishes; receipt() must reject via peer_intervals.
    probe2 = TimingProbe(sampler="live")
    probe2.phase = "call"
    second_started = threading.Event()
    second_done = threading.Event()

    class StaggeredSampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            assert parameters[0] == [77]
            def run_second():
                with probe2.observe("parser_admit"):
                    def inner(*args, **kwargs):
                        second_started.set()
                        time.sleep(0.01)
                    probe2.execute(inner, SimpleNamespace(connection=conn), "SELECT 2")
                second_done.set()
            thread = threading.Thread(target=run_second)
            thread.start()
            assert second_started.wait(timeout=5)
            time.sleep(0.005)
            thread.join(timeout=5)
            return SimpleNamespace(fetchall=lambda: [(77, "app_db", "active", "Lock")])

    with probe2.observe("parser_admit"):
        probe2.execute(lambda *a, **k: probe2.sample(StaggeredSampler()), SimpleNamespace(connection=conn), "SELECT 1")
    assert second_done.wait(timeout=5)
    probe2.close()
    statuses = [op["queries"][0]["wait"]["status"] for op in probe2.receipt()["operations"]]
    assert statuses == ["unknown", "unknown"]


@pytest.mark.parametrize("obs_source,sampler_info,extra_pending,expect_query", [
    ((("127.0.0.1", 5433), "app_db"), make_info("127.0.0.1", 5432, "postgres", 999), False, False),
    ((("/var/run/postgresql", 5432), "app_db"), make_info("127.0.0.1", 5432, "postgres", 999), False, False),
    ((("127.0.0.1", 5432), "other_db"), make_info("127.0.0.1", 5432, "postgres", 999), False, True),
    (None, make_info("127.0.0.1", 5432, "postgres", 999), False, False),
    ((("127.0.0.1", 5432), "app_db"), SimpleNamespace(backend_pid=999), False, False),
    ((("127.0.0.1", 5432), "app_db"), make_info("127.0.0.1", 5432, "postgres", 999), True, False),
])
def test_cross_source_or_unconfirmed_same_pid_remains_unknown(obs_source, sampler_info, extra_pending, expect_query):
    probe = TimingProbe(sampler="live")
    observed = query(0, 10000)
    confirmed_other = query(0, 10000)
    probe.pending = {
        1: (obs_source, 101, observed),
        2: ((("127.0.0.1", 5432), "app_db"), 202, confirmed_other),
    }
    if extra_pending:
        probe.pending[3] = (None, 101, query(0, 10000))
    queried = []

    class Sampler:
        info = sampler_info

        def execute(self, statement, parameters):
            queried.extend(parameters[0])
            rows = [(202, "app_db", "active", "Lock")]
            if 101 in parameters[0]:
                rows.append((101, "app_db", "active", "Lock"))
            return SimpleNamespace(fetchall=lambda: rows)

    probe.sample(Sampler())
    assert (101 in queried) is expect_query
    assert wait_observation(observed)["status"] == "unknown"
    if sampler_info is not None and getattr(sampler_info, "dbname", None):
        assert wait_observation(confirmed_other)["status"] == "sampled_lock"
    else:
        assert wait_observation(confirmed_other)["status"] == "unknown"


@pytest.mark.parametrize("raise_in_sqlstate", [False, True])
def test_failing_sql_cuts_off_execute_before_error_classification(monkeypatch, raise_in_sqlstate):
    clock = [0.0]
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", lambda: clock[0])
    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    conn = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=55)

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            return SimpleNamespace(fetchall=lambda: [(55, "app_db", "active", "Lock")])

    class SlowSqlStateError(RuntimeError):
        @property
        def sqlstate(self):
            clock[0] += 0.050
            probe.sample(Sampler())
            if raise_in_sqlstate:
                raise RuntimeError("secret-sqlstate-boom")
            return "57014"

    caught = SlowSqlStateError("secret-product-error")

    def perform(*args, **kwargs):
        clock[0] += 0.006
        raise caught

    with probe.observe("parser_admit"), pytest.raises(SlowSqlStateError) as exc_info:
        probe.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")
    assert exc_info.value is caught
    probe.close()
    receipt = probe.receipt()
    q = receipt["operations"][0]["queries"][0]
    # Straddling sample started before raise (at 3ms) and ended during sqlstate (at 20ms)
    straddling = {"execute_start_ms": 0, "execute_end_ms": 6, "_samples": [{"start_ms": 3, "end_ms": 20, "category": "Lock"}]}
    assert wait_observation(straddling)["status"] == "unknown"
    assert q["execute_ms"] == pytest.approx(6)
    assert q["observer_ms"] >= 50
    assert q["wait"]["status"] == "unknown"
    assert q["error"] == {
        "class": "SlowSqlStateError",
        "sqlstate": None if raise_in_sqlstate else "57014",
    }
    assert "secret" not in json.dumps(receipt)
