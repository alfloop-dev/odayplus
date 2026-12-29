"""Probe contract tests; PG controls use only their own throwaway database.

Product comparison nodes remain the existing admission/HTTP tests, not these
controls. Run live controls with INTAKE_TEST_DATABASE_URL on isolated PG16.
"""
from __future__ import annotations

import argparse
import ast
import contextvars
import hashlib
import inspect
import json
import math
import os
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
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


def run_workers(targets, timeout=10):
    """Run (fn, args) targets in threads and re-raise any worker exception."""
    errors = []
    err_lock = threading.Lock()
    threads = []

    def invoke(fn, args):
        try:
            fn(*args)
        except BaseException as exc:
            with err_lock:
                errors.append(exc)

    for fn, args in targets:
        thread = threading.Thread(target=invoke, args=(fn, args))
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    alive = [thread.name for thread in threads if thread.is_alive()]
    assert not alive, f"Worker threads did not finish within {timeout}s: {alive}"
    if errors:
        raise errors[0]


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
                    for _ in range(3):
                        probe.sample(sampler)
                probe.execute(idle_pause, SimpleNamespace(connection=actor), "SELECT 1")
            actor.rollback()

            # Overlapping executes on the same real PG16 backend PID remain unknown.
            barrier = threading.Barrier(2)
            sample_done = threading.Event()

            def overlap_worker(sample_now):
                with probe.observe("parser_admit"):
                    def hold(*args, **kwargs):
                        barrier.wait(timeout=5)
                        if sample_now:
                            try:
                                probe.sample(sampler)
                            finally:
                                sample_done.set()
                        else:
                            assert sample_done.wait(timeout=5)
                    probe.execute(hold, SimpleNamespace(connection=actor), "SELECT 1")

            run_workers([(overlap_worker, (True,)), (overlap_worker, (False,))], timeout=10)
    finally:
        probe.close()
    receipt = probe.receipt()
    assert receipt["sampler"]["stopped"]
    assert not receipt["sampler"]["errors"]
    statuses = [op["queries"][0]["wait"]["status"] for op in receipt["operations"]]
    assert statuses == ["unknown", "unknown", "unknown"]


@pytest.mark.requires_live_env
def test_pg16_unobserved_lock_sql_does_not_attribute_to_observed_on_same_connection(
    intake_blank_db, monkeypatch
):
    database = intake_blank_db
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    with database.connect() as admin:
        version = int(admin.execute("SHOW server_version_num").fetchone()[0])
        assert 160000 <= version < 170000
        admin.execute("CREATE TABLE probe_unobs (id integer PRIMARY KEY, value integer)")
        admin.execute("INSERT INTO probe_unobs VALUES (1, 0)")

    probe = TimingProbe(delay_ms=0, sample_ms=100, sampler="live")
    probe.phase = "call"
    probe.install()
    try:
        # Stop background polling so our sampling points are strictly synchronized
        # with the confirmed server Lock state; Cursor.execute remains wrapped.
        probe.stop.set()
        if probe.thread:
            probe.thread.join(timeout=5)
            assert not probe.thread.is_alive()
        with (
            database.connect(autocommit=False) as blocker,
            database.connect(autocommit=False) as actor,
            database.connect(autocommit=True) as sampler,
        ):
            actor_pid = actor.info.backend_pid
            blocker.execute("SELECT * FROM probe_unobs WHERE id=1 FOR UPDATE").fetchone()

            unobs_started = threading.Event()
            obs_result = []
            worker_errors = []
            err_lock = threading.Lock()

            def record_worker(fn):
                try:
                    fn()
                except BaseException as exc:
                    with err_lock:
                        worker_errors.append(exc)

            def unobserved_update():
                unobs_started.set()
                actor.execute("UPDATE probe_unobs SET value=1 WHERE id=1")

            def observed_select():
                with probe.observe("parser_admit"):
                    obs_result.append(actor.execute("SELECT 1").fetchone())

            t_unobs = threading.Thread(target=record_worker, args=(unobserved_update,))
            t_obs = None
            t_unobs.start()
            try:
                assert unobs_started.wait(timeout=5)
                deadline = time.monotonic() + 10
                state_row = None
                while time.monotonic() < deadline:
                    state_row = sampler.execute(
                        "SELECT state, wait_event_type FROM pg_stat_activity WHERE pid=%s",
                        (actor_pid,),
                    ).fetchone()
                    if state_row == ("active", "Lock"):
                        break
                    time.sleep(0.01)
                assert state_row == ("active", "Lock"), f"Server Lock not reached: {state_row}"

                t_obs = threading.Thread(target=record_worker, args=(observed_select,))
                t_obs.start()

                deadline = time.monotonic() + 5
                registered = False
                while time.monotonic() < deadline:
                    with probe.lock:
                        registered = any(
                            q is not None and q["execute_start_ms"] is not None
                            for _, _, q in probe.pending.values()
                        )
                    if registered:
                        break
                    time.sleep(0.005)
                assert registered, "Observed execute did not register before sampling"

                probe.sample(sampler)
                probe.sample(sampler)
                state_after = sampler.execute(
                    "SELECT state, wait_event_type FROM pg_stat_activity WHERE pid=%s",
                    (actor_pid,),
                ).fetchone()
                assert state_after == ("active", "Lock"), f"Lock released during sample: {state_after}"
            finally:
                blocker.rollback()
                t_unobs.join(timeout=10)
                if t_obs is not None:
                    t_obs.join(timeout=10)
            assert not t_unobs.is_alive()
            assert t_obs is not None and not t_obs.is_alive()
            if worker_errors:
                raise worker_errors[0]
            assert obs_result == [(1,)]
            actor.rollback()
        with database.connect() as verifier:
            assert verifier.execute("SELECT value FROM probe_unobs WHERE id=1").fetchone() == (0,)
    finally:
        probe.close()
    receipt = probe.receipt()
    assert receipt["sampler"]["stopped"] is True
    assert not receipt["sampler"]["errors"]
    assert not probe.pending
    observed = receipt["operations"][0]["queries"][0]
    assert observed["wait"]["status"] == "unknown"
    assert "Lock" not in observed["wait"]["categories"]
    assert observed["wait"]["unknown_samples"] >= 2
    assert "unobserved_intervals" not in json.dumps(receipt)


@pytest.mark.requires_live_env
def test_pg16_current_checkout_6ms_deadline_expiry_persisted_unchanged(tmp_path):
    """Current-checkout 6ms control; independent from baseline b0c38536 4ms receipt."""
    dsn = os.environ.get("INTAKE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("INTAKE_TEST_DATABASE_URL is not set")
    source = tmp_path / "test_current_checkout_6ms_expiry_rollback.py"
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

def test_current_checkout_6ms_deadline_expiry_keeps_persisted_unchanged(parser_admission_case, monkeypatch):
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
    output = tmp_path / "current_checkout_6ms_expiry.jsonl"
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
    late_errors = []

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

    def run_late_sample():
        try:
            probe.sample(Sampler(late=True))
        except BaseException as exc:
            late_errors.append(exc)

    def execute(*args):
        probe.sample(Sampler(late=False))
        probe.thread = threading.Thread(target=run_late_sample, daemon=True)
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
    if late_errors:
        raise late_errors[0]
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
    sample_done = threading.Event()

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
                    try:
                        probe.sample(Sampler())
                    finally:
                        sample_done.set()
                else:
                    assert sample_done.wait(timeout=5)
            probe.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")

    run_workers([(worker, (conn_a, True)), (worker, (conn_b, False))], timeout=10)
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

        run_workers([
            (ctx1.run, (shared_worker, conn_a)),
            (ctx2.run, (shared_worker, conn_b)),
        ], timeout=10)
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
    sample_done = threading.Event()

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            pytest.fail("Sampler must not query an ambiguous overlapping PID")

    def run_op(take_sample):
        with probe.observe("parser_admit"):
            def perform(*args, **kwargs):
                barrier.wait(timeout=5)
                if take_sample:
                    try:
                        probe.sample(Sampler())
                    finally:
                        sample_done.set()
                else:
                    assert sample_done.wait(timeout=5)
            probe.execute(perform, SimpleNamespace(connection=conn), "SELECT 1")

    run_workers([(run_op, (True,)), (run_op, (False,))], timeout=10)
    probe.close()
    receipt = probe.receipt()
    assert [op["queries"][0]["wait"]["status"] for op in receipt["operations"]] == ["unknown", "unknown"]

    # Case 2: Staggered overlap where query B starts after sample() snapshots pending
    # and before sample() finishes; receipt() must reject via peer_intervals.
    probe2 = TimingProbe(sampler="live")
    probe2.phase = "call"
    second_started = threading.Event()
    release_second = threading.Event()
    second_errors = []

    class StaggeredSampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            assert parameters[0] == [77]

            def run_second():
                try:
                    with probe2.observe("parser_admit"):
                        def inner(*args, **kwargs):
                            second_started.set()
                            assert release_second.wait(timeout=5)
                        probe2.execute(inner, SimpleNamespace(connection=conn), "SELECT 2")
                except BaseException as exc:
                    second_errors.append(exc)

            thread = threading.Thread(target=run_second)
            thread.start()
            assert second_started.wait(timeout=5)
            release_second.set()
            thread.join(timeout=5)
            assert not thread.is_alive()
            if second_errors:
                raise second_errors[0]
            return SimpleNamespace(fetchall=lambda: [(77, "app_db", "active", "Lock")])

    with probe2.observe("parser_admit"):
        probe2.execute(lambda *a, **k: probe2.sample(StaggeredSampler()), SimpleNamespace(connection=conn), "SELECT 1")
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


@pytest.mark.parametrize("unobs_conn,expect_queried", [
    (make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=77), False),
    (make_connection(host="127.0.0.1", port=5432, dbname="other_db", backend_pid=77), False),
    (type("UnconfirmedConn", (), {"info": SimpleNamespace(backend_pid=77)})(), False),
    (type("NoPidConn", (), {"info": SimpleNamespace(backend_pid=None)})(), False),
    (make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=88), True),
])
def test_unobserved_execute_overlap_handling(unobs_conn, expect_queried):
    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    obs_conn = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=77)
    barrier = threading.Barrier(2)
    sample_done = threading.Event()
    queried = []

    class Sampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            queried.extend(parameters[0])
            return SimpleNamespace(fetchall=lambda: [(77, "app_db", "active", "Lock")])

    def unobserved():
        def perform(*args, **kwargs):
            barrier.wait(timeout=5)
            assert sample_done.wait(timeout=5)
        probe.execute(perform, SimpleNamespace(connection=unobs_conn), "UPDATE t SET v=1")

    def observed():
        with probe.observe("parser_admit"):
            def perform(*args, **kwargs):
                barrier.wait(timeout=5)
                try:
                    probe.sample(Sampler())
                finally:
                    sample_done.set()
            probe.execute(perform, SimpleNamespace(connection=obs_conn), "SELECT 1")

    run_workers([(unobserved, ()), (observed, ())], timeout=10)
    assert not probe.pending
    probe.close()
    receipt = probe.receipt()
    assert (77 in queried) is expect_queried
    expected_status = "sampled_lock" if expect_queried else "unknown"
    assert receipt["operations"][0]["queries"][0]["wait"]["status"] == expected_status
    assert "unobserved_intervals" not in json.dumps(receipt)


def test_staggered_and_unfinished_unobserved_execute_stay_unknown():
    # Case 1: Unobserved execute starts after sample() snapshots pending and before
    # sample() finishes; receipt() must reject via peer_intervals.
    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    conn = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=77)
    unobs_started = threading.Event()
    release_unobs = threading.Event()
    worker_errors = []

    class StaggeredSampler:
        info = make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            assert parameters[0] == [77]

            def run_unobserved():
                try:
                    def inner(*args, **kwargs):
                        unobs_started.set()
                        assert release_unobs.wait(timeout=5)
                    probe.execute(inner, SimpleNamespace(connection=conn), "UPDATE t SET v=1")
                except BaseException as exc:
                    worker_errors.append(exc)

            thread = threading.Thread(target=run_unobserved)
            thread.start()
            assert unobs_started.wait(timeout=5)
            release_unobs.set()
            thread.join(timeout=5)
            assert not thread.is_alive()
            if worker_errors:
                raise worker_errors[0]
            return SimpleNamespace(fetchall=lambda: [(77, "app_db", "active", "Lock")])

    with probe.observe("parser_admit"):
        probe.execute(lambda *a, **k: probe.sample(StaggeredSampler()), SimpleNamespace(connection=conn), "SELECT 1")
    probe.close()
    assert probe.receipt()["operations"][0]["queries"][0]["wait"]["status"] == "unknown"

    # Case 2: Unobserved execute still in flight (end_ms is None) when receipt() runs.
    probe2 = TimingProbe(sampler="live")
    probe2.phase = "call"
    with probe2.observe("parser_admit"):
        def take_sample(*args, **kwargs):
            probe2.sample(SimpleNamespace(
                info=make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999),
                execute=lambda stmt, params: SimpleNamespace(fetchall=lambda: [(77, "app_db", "active", "Lock")]),
            ))
        probe2.execute(take_sample, SimpleNamespace(connection=conn), "SELECT 1")
    with probe2.lock:
        sample_start = probe2.operations[0]["queries"][0]["execute_start_ms"]
        probe2.unobserved_intervals.append({
            "id": 999,
            "source": (("127.0.0.1", 5432), "app_db"),
            "pid": 77,
            "start_ms": sample_start,
            "end_ms": None,
        })
    probe2.close()
    assert probe2.receipt()["operations"][0]["queries"][0]["wait"]["status"] == "unknown"


def test_parallel_sibling_stages_do_not_cross_count_and_parent_is_inclusive(monkeypatch):
    clock = [0.0]
    clock_lock = threading.Lock()

    def advance(seconds):
        with clock_lock:
            clock[0] += seconds
            return clock[0]

    def read_clock():
        with clock_lock:
            return clock[0]

    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", read_clock)
    probe = TimingProbe(sampler="off")
    probe.phase = "call"
    conn = make_connection(backend_pid=10)
    enter_barrier = threading.Barrier(2)
    exit_barrier = threading.Barrier(2)

    a_sql_done = threading.Event()
    b_sql_done = threading.Event()

    class Stages:
        def parent(self):
            ctx1 = contextvars.copy_context()
            ctx2 = contextvars.copy_context()
            run_workers([
                (ctx1.run, (self.sibling_a,)),
                (ctx2.run, (self.sibling_b,)),
            ], timeout=10)

        def sibling_a(self):
            enter_barrier.wait(timeout=5)
            probe.execute(
                lambda *a, **k: advance(0.010),
                SimpleNamespace(connection=conn),
                "WITH observed AS MATERIALIZED SELECT 1",
            )
            a_sql_done.set()
            assert b_sql_done.wait(timeout=5)
            # Simulate an interrupted/incomplete SQL inside sibling_a.
            with pytest.raises(RuntimeError):
                probe.execute(
                    lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
                    SimpleNamespace(connection=conn),
                    "SELECT incomplete",
                )
            exit_barrier.wait(timeout=5)

        def sibling_b(self):
            enter_barrier.wait(timeout=5)
            assert a_sql_done.wait(timeout=5)
            probe.execute(
                lambda *a, **k: advance(0.025),
                SimpleNamespace(connection=conn),
                "SELECT 2",
            )
            b_sql_done.set()
            exit_barrier.wait(timeout=5)

    probe.wrap_stage(Stages, "parent")
    probe.wrap_stage(Stages, "sibling_a")
    probe.wrap_stage(Stages, "sibling_b")
    stages = Stages()
    with probe.observe("parser_admit"):
        probe.execute(lambda *a, **k: advance(0.005), SimpleNamespace(connection=conn), "SELECT top")
        stages.parent()
    # Mark sibling_a's second SQL as incomplete (end_ms=None) to verify
    # incomplete_sql_count stays scoped to sibling_a + parent + operation.
    with probe.lock:
        for q in probe.operations[0]["queries"]:
            if q["error"] is not None:
                q["end_ms"] = None
    probe.close()
    op = probe.receipt()["operations"][0]
    by_name = {s["name"]: s for s in op["stages"]}
    s_a = by_name["Stages.sibling_a"]
    s_b = by_name["Stages.sibling_b"]
    s_p = by_name["Stages.parent"]
    assert (s_a["sql_count"], s_a["incomplete_sql_count"], s_a["deadline_sql_count"]) == (1, 1, 1)
    assert s_a["execute_ms"] == pytest.approx(10.0)
    assert (s_b["sql_count"], s_b["incomplete_sql_count"], s_b["deadline_sql_count"]) == (1, 0, 0)
    assert s_b["execute_ms"] == pytest.approx(25.0)
    assert (s_p["sql_count"], s_p["incomplete_sql_count"], s_p["deadline_sql_count"]) == (2, 1, 1)
    assert s_p["execute_ms"] == pytest.approx(35.0)
    assert (op["sql_count"], op["incomplete_sql_count"], op["deadline_sql_count"]) == (3, 1, 1)
    assert op["execute_ms"] == pytest.approx(40.0)


def test_clock_boundary_consistency_across_error_classification(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", lambda: clock[0])
    probe = TimingProbe(sampler="off")
    probe.phase = "call"

    class FakeBudget:
        def __init__(self):
            self._monotonic_deadline = 0.750
            self.deadline = datetime.now(UTC)

    class CrossingError(RuntimeError):
        @property
        def sqlstate(self):
            clock[0] = 0.800  # crosses 750ms root deadline during error classification
            return "57014"

    class Box:
        def failing_stage(self):
            clock[0] = 0.700
            raise CrossingError("secret")

    probe.wrap_stage(Box, "failing_stage")
    box = Box()
    with pytest.raises(CrossingError), probe.observe("parser_admit") as op:
        budget = FakeBudget()
        op["_budgets"].append(budget)
        probe.budget_observations[budget] = {
            "init_start_ms": 0.0,
            "init_end_ms": 0.0,
            "initial_monotonic_deadline_ms": 750.0,
            "_initial_sql_deadline": budget.deadline,
        }
        box.failing_stage()
    probe.close()
    op_receipt = probe.receipt()["operations"][0]
    stage = op_receipt["stages"][0]
    assert stage["end_ms"] == pytest.approx(700.0)
    assert stage["root_remaining_end_ms"] == pytest.approx(50.0)
    assert stage["end_ms"] + stage["root_remaining_end_ms"] == pytest.approx(750.0)
    assert op_receipt["end_ms"] == pytest.approx(800.0)
    assert op_receipt["root_remaining_end_ms"] == pytest.approx(-50.0)
    assert op_receipt["end_ms"] + op_receipt["root_remaining_end_ms"] == pytest.approx(750.0)


def test_clock_boundary_consistency_across_lock_acquisition(monkeypatch):
    from modules.listing.application.native_intake_parser_prerequisites import (
        NativeParserCommandBudget,
    )

    clock = [0.0]
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", lambda: clock[0])

    class Source:
        engine = None

        def _clock(self):
            return datetime.now(UTC)

        def _admission_budget(self, deadline):
            pass

    class AdvancingLock:
        def __init__(self, real_lock, step_s):
            self._real = real_lock
            self._step_s = step_s
            self.active = False

        def __enter__(self):
            self._real.acquire()
            if self.active:
                clock[0] += self._step_s
            return self

        def __exit__(self, exc_type, exc, tb):
            self._real.release()

    probe = TimingProbe(sampler="off")
    probe.phase = "call"
    lock_proxy = AdvancingLock(probe.lock, step_s=0.200)
    probe.lock = lock_proxy
    probe.install()
    try:
        class Box:
            def work(self):
                clock[0] = 0.700

        probe.wrap_stage(Box, "work")
        box = Box()
        with probe.observe("parser_admit"):
            NativeParserCommandBudget(Source())
            clock[0] = 0.600
            lock_proxy.active = True
            box.work()
    finally:
        lock_proxy.active = False
        probe.close()
    op_receipt = probe.receipt()["operations"][0]
    stage = op_receipt["stages"][0]
    assert op_receipt["budgets"][0]["initial_monotonic_deadline_ms"] == pytest.approx(750.0)
    assert stage["start_ms"] == pytest.approx(600.0)
    assert stage["root_remaining_start_ms"] == pytest.approx(150.0)
    assert stage["start_ms"] + stage["root_remaining_start_ms"] == pytest.approx(750.0)
    assert stage["end_ms"] == pytest.approx(700.0)
    assert stage["root_remaining_end_ms"] == pytest.approx(50.0)
    assert stage["end_ms"] + stage["root_remaining_end_ms"] == pytest.approx(750.0)
    assert op_receipt["end_ms"] == pytest.approx(900.0)
    assert op_receipt["root_remaining_end_ms"] == pytest.approx(-150.0)
    assert op_receipt["end_ms"] + op_receipt["root_remaining_end_ms"] == pytest.approx(750.0)


BASELINE_SHA = "b0c385360760ced4fee41853db00d540374107c0"
CANDIDATE_SHA = "855efe4e384fbf9ce32951b5607ca2074353fb89"
_ADMISSION_TEST_PREFIX = "tests/integration/test_native_intake_parser_admission_postgresql.py::"
_REQUESTS_TEST_PREFIX = "tests/integration/test_native_intake_assisted_entry_requests_postgresql.py::"
_LOCK_WAIT_NODE = _ADMISSION_TEST_PREFIX + "test_admission_lock_wait_uses_the_original_root_and_rolls_back"
_PURE_RETURN_NODE = (
    _ADMISSION_TEST_PREFIX + "test_admission_and_replay_do_not_query_sql_for_consecutive_pure_returns"
)
MATRIX_NODES = [
    _ADMISSION_TEST_PREFIX
    + "test_admission_writes_roll_back_together_when_final_authority_or_audit_is_lost[key_after_enqueue]",
    _REQUESTS_TEST_PREFIX + "test_closed_human_input_and_exact_replay_intent[changed_replay]",
    _REQUESTS_TEST_PREFIX
    + "test_request_and_replay_require_both_current_human_and_current_manual_source[disabled-True]",
]
CONTROL_NODES = [
    _ADMISSION_TEST_PREFIX + "test_parser_budget_sets_both_actual_local_timeouts_and_expiry_preserves_them",
    _LOCK_WAIT_NODE,
    _PURE_RETURN_NODE,
]
SAMPLING_FAILURE_NODES = [_LOCK_WAIT_NODE, _PURE_RETURN_NODE]
ROOT_REGRESSION_NODES = [
    _ADMISSION_TEST_PREFIX + name
    for name in (
        "test_admission_original_deadline_expires_after_writes_without_partial_commit[after_enqueue]",
        "test_admission_original_deadline_expires_after_writes_without_partial_commit[after_final_confirmation]",
        "test_final_admission_check_retains_the_earlier_source_deadline[new]",
        "test_final_admission_check_retains_the_earlier_source_deadline[replay]",
        "test_admission_version_conflict_writes_nothing",
        "test_admission_writes_roll_back_together_when_final_authority_or_audit_is_lost[audit]",
    )
]
BASELINE_4MS_ROLLBACK_NODE = (
    "test_baseline_4ms_rollback.py::"
    "test_baseline_key_after_enqueue_deadline_expiry_persisted_unchanged"
)
TOOLING_TARGET_NODE = "tests/tooling/test_native_intake_parser_timing.py"
NODE_REQUIRED_CALL_KINDS: dict[str, frozenset[str]] = {
    MATRIX_NODES[0]: frozenset({"parser_admit"}),
    MATRIX_NODES[1]: frozenset({"http"}),
    MATRIX_NODES[2]: frozenset({"http"}),
    BASELINE_4MS_ROLLBACK_NODE: frozenset({"parser_admit"}),
    CONTROL_NODES[0]: frozenset(),
    CONTROL_NODES[1]: frozenset({"parser_admit"}),
    CONTROL_NODES[2]: frozenset({"parser_admit"}),
    **{node: frozenset({"parser_admit"}) for node in ROOT_REGRESSION_NODES},
}
MATRIX_GROUP_SPECS = (
    {
        "label": "tooling",
        "variant": None,
        "delay_ms": 0,
        "sampler": "not_loaded",
        "expects_plugin_receipt": False,
        "expected_nodes": None,
        "expected_calls": None,
        "zero_operation_nodes": frozenset(),
    },
    *(
        {
            "label": f"{variant}-{delay}ms",
            "variant": variant,
            "delay_ms": delay,
            "sampler": "live",
            "expects_plugin_receipt": True,
            "expected_nodes": tuple(MATRIX_NODES),
            "expected_calls": len(MATRIX_NODES),
            "zero_operation_nodes": frozenset(),
        }
        for delay in (0, 2, 4)
        for variant in ("baseline", "candidate")
    ),
    {
        "label": "baseline-4ms-rollback",
        "variant": "baseline",
        "delay_ms": 4,
        "sampler": "live",
        "expects_plugin_receipt": True,
        "expected_nodes": (BASELINE_4MS_ROLLBACK_NODE,),
        "expected_calls": 1,
        "zero_operation_nodes": frozenset(),
    },
    {
        "label": "candidate-unloaded",
        "variant": "candidate",
        "delay_ms": 0,
        "sampler": "not_loaded",
        "expects_plugin_receipt": False,
        "expected_nodes": tuple(MATRIX_NODES),
        "expected_calls": len(MATRIX_NODES),
        "zero_operation_nodes": frozenset(),
    },
    {
        "label": "candidate-sampler-off",
        "variant": "candidate",
        "delay_ms": 0,
        "sampler": "off",
        "expects_plugin_receipt": True,
        "expected_nodes": tuple(MATRIX_NODES),
        "expected_calls": len(MATRIX_NODES),
        "zero_operation_nodes": frozenset(),
    },
    {
        "label": "candidate-controls",
        "variant": "candidate",
        "delay_ms": 0,
        "sampler": "live",
        "expects_plugin_receipt": True,
        "expected_nodes": tuple(CONTROL_NODES),
        "expected_calls": len(CONTROL_NODES),
        "zero_operation_nodes": frozenset({CONTROL_NODES[0]}),
    },
    {
        "label": "sampling-failure",
        "variant": "candidate",
        "delay_ms": 0,
        "sampler": "fail",
        "expects_plugin_receipt": True,
        "expected_nodes": tuple(SAMPLING_FAILURE_NODES),
        "expected_calls": len(SAMPLING_FAILURE_NODES),
        "zero_operation_nodes": frozenset(),
    },
    {
        "label": "root-regressions",
        "variant": "candidate",
        "delay_ms": 0,
        "sampler": "live",
        "expects_plugin_receipt": True,
        "expected_nodes": tuple(ROOT_REGRESSION_NODES),
        "expected_calls": len(ROOT_REGRESSION_NODES),
        "zero_operation_nodes": frozenset(),
    },
)
SUMMARY_ORDER = [spec["label"] for spec in MATRIX_GROUP_SPECS]
MATRIX_GROUP_BY_LABEL = {spec["label"]: spec for spec in MATRIX_GROUP_SPECS}


def _expected_junit_classname(nodeid: str) -> str:
    module_path = nodeid.split("::", 1)[0]
    if module_path.endswith(".py"):
        module_path = module_path[:-3]
    return module_path.replace("/", ".")


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_selected_labels(labels: list[str] | tuple[str, ...] | None) -> tuple[str, list[str]]:
    """Validate optional matrix labels and return (run_scope, ordered_labels)."""
    if not labels:
        return "full", list(SUMMARY_ORDER)
    unknown: list[str] = []
    seen_unknown: set[str] = set()
    seen_valid: set[str] = set()
    duplicates: list[str] = []
    seen_dup: set[str] = set()
    for label in labels:
        if label not in MATRIX_GROUP_BY_LABEL:
            if label not in seen_unknown:
                unknown.append(label)
                seen_unknown.add(label)
        elif label in seen_valid:
            if label not in seen_dup:
                duplicates.append(label)
                seen_dup.add(label)
        else:
            seen_valid.add(label)
    if unknown:
        raise SystemExit(f"Unknown matrix label(s): {', '.join(unknown)}")
    if duplicates:
        raise SystemExit(f"Duplicate matrix label(s): {', '.join(duplicates)}")
    selected = [label for label in SUMMARY_ORDER if label in seen_valid]
    run_scope = "full" if len(selected) == len(SUMMARY_ORDER) else "partial"
    return run_scope, selected

BASELINE_4MS_ROLLBACK_HARNESS = '''import json
import pytest
from modules.listing.application.native_intake_parser_policy import (
    JOB_TYPE,
    SIGNING_KEY_ENV,
    NativeParserConflict,
)
from tests.conftest import intake_db as intake_db, intake_pg_server as intake_pg_server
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


def test_baseline_key_after_enqueue_deadline_expiry_persisted_unchanged(
    parser_admission_case, monkeypatch, record_property
):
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
    raised = None
    try:
        try:
            admit(case)
        except Exception as exc:
            raised = type(exc).__name__
            record_property("baseline_raised_class", raised)
            record_property(
                "baseline_raised_is_deadline",
                isinstance(exc, NativeParserConflict)
                and str(exc) == "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED",
            )
            raise
    finally:
        unchanged = persisted(case) == original
        record_property("baseline_fault_reached", json.dumps(reached))
        record_property("baseline_rollback_unchanged", unchanged)
        assert unchanged, "Baseline persisted state mutated after exception!"
'''

SCALAR_PROPERTY_ALLOWLIST = {
    "parser_admission_fault_reached",
    "parser_admission_fault_rollback_unchanged",
    "baseline_fault_reached",
    "baseline_raised_class",
    "baseline_raised_is_deadline",
    "baseline_rollback_unchanged",
}
JSON_PROPERTY_KEY_ALLOWLIST = {
    "parser_admission_lock_wait": ("duration_ms", "sqlstate"),
    "parser_admission_new": ("duration_ms", "sql_count", "deadline_sql_count", "sql_ms"),
    "parser_admission_replay": ("duration_ms", "sql_count", "deadline_sql_count", "sql_ms"),
}
FORBIDDEN_SUMMARY_TOKENS = (
    "oday_native_parser_",
    "parser_engineering_database",
    "parser_normal_close_observations",
    "parser_normal_close_drain_seconds",
    '"oid"',
    '"pid"',
    "127.0.0.1",
    "postgresql://",
    "/" "home" "/",
    "unobserved_intervals",
    "secret",
)


def _read_cpu_ticks() -> tuple[int, int]:
    values = [int(x) for x in Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:9]]
    return sum(values), values[3] + values[4]


def _cpu_busy_percent(before: tuple[int, int], after: tuple[int, int]) -> float:
    return round(100 * (1 - (after[1] - before[1]) / max(1, after[0] - before[0])), 1)


def _cpu_pressure_total() -> int | None:
    psi = Path("/proc/pressure/cpu")
    if not psi.is_file():
        return None
    return int(psi.read_text(encoding="utf-8").splitlines()[0].rsplit("=", 1)[1])


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _probe_sha256(root: Path) -> str:
    return _file_sha256(root / "tests/support/native_intake_parser_timing.py")


def _extract_git_archive(repo: Path, sha: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    archive_proc = subprocess.Popen(
        ["git", "-C", str(repo), "archive", "--format=tar", sha],
        stdout=subprocess.PIPE,
    )
    assert archive_proc.stdout is not None
    try:
        subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive_proc.stdout, check=True)
    finally:
        archive_proc.stdout.close()
    rc = archive_proc.wait()
    if rc != 0:
        raise RuntimeError(f"git archive failed for {sha} with exit code {rc}")


def prepare_matrix_archives(repo: Path, archive_root: Path) -> dict[str, str]:
    """Ensure baseline/candidate archives have the exact repo probe and rollback harness."""
    archive_root.mkdir(parents=True, exist_ok=True)
    probe_src = repo / "tests/support/native_intake_parser_timing.py"
    expected_probe_sha = _file_sha256(probe_src)
    probe_bytes = probe_src.read_bytes()
    for variant, sha in (("baseline", BASELINE_SHA), ("candidate", CANDIDATE_SHA)):
        dest = archive_root / variant
        if not dest.exists():
            _extract_git_archive(repo, sha, dest)
        probe_dst = dest / "tests/support/native_intake_parser_timing.py"
        probe_dst.parent.mkdir(parents=True, exist_ok=True)
        probe_dst.write_bytes(probe_bytes)
        actual_sha = _file_sha256(probe_dst)
        if actual_sha != expected_probe_sha:
            raise RuntimeError(f"Probe SHA mismatch for {variant}: {actual_sha} != {expected_probe_sha}")
    harness_path = archive_root / "test_baseline_4ms_rollback.py"
    harness_path.write_text(BASELINE_4MS_ROLLBACK_HARNESS, encoding="utf-8")
    return {
        "probe_sha256": expected_probe_sha,
        "rollback_harness_sha256": _file_sha256(harness_path),
    }


def wait_for_quiet_cpu(
    max_psi: float | None,
    timeout_seconds: float,
    streak_needed: int = 2,
    poll_seconds: float = 5.0,
) -> float:
    """Wait until CPU pressure avg10 stays below max_psi for consecutive readings.

    Inspects only host CPU pressure, never test outcomes, and never retries tests.
    """
    psi_path = Path("/proc/pressure/cpu")
    if max_psi is None or not psi_path.is_file():
        return 0.0
    started = time.monotonic()
    deadline = started + timeout_seconds
    streak = 0
    while streak < streak_needed:
        line = psi_path.read_text(encoding="utf-8").splitlines()[0]
        avg10 = float(line.split("avg10=", 1)[1].split()[0])
        streak = streak + 1 if avg10 < max_psi else 0
        if streak >= streak_needed:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Host CPU pressure avg10 stayed >= {max_psi}% (last={avg10}%) for {timeout_seconds}s"
            )
        time.sleep(min(poll_seconds, remaining))
    return round(time.monotonic() - started, 3)


def _filter_allowlisted_properties(raw_props: dict) -> dict:
    clean: dict = {}
    for key, value in raw_props.items():
        if key in SCALAR_PROPERTY_ALLOWLIST:
            clean[key] = value
        elif key in JSON_PROPERTY_KEY_ALLOWLIST:
            try:
                parsed = json.loads(value) if isinstance(value, str) else value
            except Exception:
                continue
            if isinstance(parsed, dict):
                clean[key] = {k: parsed[k] for k in JSON_PROPERTY_KEY_ALLOWLIST[key] if k in parsed}
    return clean


def _scan_forbidden_tokens(output_dir: Path) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    targets = [output_dir / "deidentified-summary.json", *sorted(output_dir.glob("*.jsonl"))]
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_SUMMARY_TOKENS:
            if token in text:
                hits.append({"file": path.name, "token": token})
    return hits


def _expected_node_refs_for_spec(spec: dict) -> dict[str, str]:
    nodes = spec["expected_nodes"] if spec["expected_nodes"] is not None else (TOOLING_TARGET_NODE,)
    return {hashlib.sha256(n.encode()).hexdigest(): n for n in nodes}


def _validate_run_meta(meta: object) -> list[str]:
    if not isinstance(meta, dict):
        return ["meta_not_object"]
    errors: list[str] = []
    if meta.get("baseline_sha") != BASELINE_SHA:
        errors.append("meta_baseline_sha_mismatch")
    if meta.get("candidate_sha") != CANDIDATE_SHA:
        errors.append("meta_candidate_sha_mismatch")
    for key in ("head", "probe_sha256", "tooling_test_sha256", "rollback_harness_sha256"):
        val = meta.get(key)
        if not isinstance(val, str) or not val:
            errors.append(f"meta_invalid_{key}")
    pg_ver = meta.get("pg_server_version_num")
    if not _is_strict_int(pg_ver) or not (160000 <= pg_ver < 170000):
        errors.append("meta_invalid_pg_version")
    return errors


def _add_unique_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def summarize_matrix_run(
    output_dir: Path,
    expected_labels: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Create strictly allowlisted deidentified-summary.json and audit completeness/tokens."""
    meta = json.loads((output_dir / "run-meta.json").read_text(encoding="utf-8"))
    meta_errors = _validate_run_meta(meta)
    if expected_labels is not None:
        run_scope, selected_labels = _resolve_selected_labels(expected_labels)
    else:
        raw_selected = meta.get("selected_labels") if isinstance(meta, dict) else None
        if raw_selected is None:
            selected_labels = list(SUMMARY_ORDER)
        else:
            if (
                not isinstance(raw_selected, list)
                or not raw_selected
                or not all(isinstance(x, str) and x for x in raw_selected)
            ):
                raise SystemExit("Invalid selected_labels in run-meta.json")
            _, selected_labels = _resolve_selected_labels(raw_selected)
        raw_scope = meta.get("run_scope") if isinstance(meta, dict) else None
        if raw_scope == "full":
            if raw_selected is not None and set(selected_labels) != set(SUMMARY_ORDER):
                raise SystemExit("run_scope='full' requires all matrix labels in selected_labels")
            run_scope = "full"
            selected_labels = list(SUMMARY_ORDER)
        elif raw_scope in (None, "partial"):
            run_scope = "full" if len(selected_labels) == len(SUMMARY_ORDER) else "partial"
        else:
            raise SystemExit(f"Invalid run_scope in run-meta.json: {raw_scope}")

    runs = []
    missing_labels: list[str] = []
    actual_label_counts: Counter[str] = Counter()
    identity_mismatch_labels: list[str] = []
    budget_violations = 0
    boundary_violations = 0
    sampler_stop_failures = 0
    valid_junit_outcomes = {"passed", "failure", "setup_error", "skipped"}
    valid_phases = {"setup", "call", "teardown"}
    valid_phase_outcomes = {"passed", "failed", "skipped"}
    valid_op_kinds = {"parser_admit", "http"}

    for declared_label in selected_labels:
        spec = MATRIX_GROUP_BY_LABEL[declared_label]
        expected_calls = spec["expected_calls"]
        expected_nodes = spec["expected_nodes"]
        expected_node_refs = _expected_node_refs_for_spec(spec)
        expected_source = (
            BASELINE_SHA
            if spec["variant"] == "baseline"
            else (CANDIDATE_SHA if spec["variant"] == "candidate" else meta.get("head"))
        )
        expects_plugin_receipt = spec["expects_plugin_receipt"]
        zero_operation_nodes = spec["zero_operation_nodes"]
        exit_json = output_dir / f"{declared_label}-exit.json"
        if not exit_json.exists():
            missing_labels.append(declared_label)
            continue

        reasons: list[str] = []
        identity_mismatch = False
        try:
            raw = json.loads(exit_json.read_text(encoding="utf-8"))
        except Exception:
            raw = None
        if not isinstance(raw, dict):
            raw = {}
            _add_unique_reason(reasons, "malformed_exit_record")
            identity_mismatch = True

        actual_label = raw.get("label")
        if isinstance(actual_label, str):
            actual_label_counts[actual_label] += 1
        if actual_label != declared_label:
            _add_unique_reason(reasons, f"label_mismatch:{actual_label}!={declared_label}")
            identity_mismatch = True
        if raw.get("source") != expected_source:
            _add_unique_reason(reasons, "source_mismatch")
            identity_mismatch = True
        if raw.get("head") != meta.get("head"):
            _add_unique_reason(reasons, "head_mismatch")
            identity_mismatch = True
        if raw.get("probe_sha256") != meta.get("probe_sha256"):
            _add_unique_reason(reasons, "probe_sha_mismatch")
            identity_mismatch = True
        if declared_label == "tooling" and raw.get("tooling_test_sha256") != meta.get("tooling_test_sha256"):
            _add_unique_reason(reasons, "tooling_test_sha_mismatch")
            identity_mismatch = True
        raw_delay = raw.get("delay_ms")
        if not _is_finite_number(raw_delay) or float(raw_delay) != float(spec["delay_ms"]):
            _add_unique_reason(reasons, "delay_mismatch")
            identity_mismatch = True
        if raw.get("sampler") != spec["sampler"]:
            _add_unique_reason(reasons, "sampler_mismatch")
            identity_mismatch = True
        if raw.get("node_refs") != expected_node_refs:
            _add_unique_reason(reasons, "node_refs_mismatch")
            identity_mismatch = True

        exit_code = raw.get("exit_code")
        counts = raw.get("counts")
        raw_cases = raw.get("cases")
        load_before = raw.get("load_before")
        load_after = raw.get("load_after")
        rec = {
            "label": declared_label,
            "declared_label": declared_label,
            "actual_label": actual_label,
            "source": raw.get("source"),
            "head": raw.get("head"),
            "probe_sha256": raw.get("probe_sha256"),
            "tooling_test_sha256": raw.get("tooling_test_sha256"),
            "delay_ms": raw_delay,
            "sampler": raw.get("sampler"),
            "exit_code": exit_code,
            "elapsed_seconds": raw.get("elapsed_seconds"),
            "waited_for_quiet_seconds": raw.get("waited_for_quiet_seconds", 0.0),
            "host_cpu_busy_percent": raw.get("host_cpu_busy_percent"),
            "cpu_pressure_some_percent": raw.get("cpu_pressure_some_percent"),
            "load_before": [round(x, 2) for x in load_before] if isinstance(load_before, list) else None,
            "load_after": [round(x, 2) for x in load_after] if isinstance(load_after, list) else None,
            "counts": counts if isinstance(counts, dict) else None,
            "test_exit": {
                "exit_code": exit_code,
                "status": (
                    "passed"
                    if exit_code == 0 and not isinstance(exit_code, bool)
                    else ("timeout" if exit_code is None else "nonzero")
                ),
                "passed": counts.get("passed") if isinstance(counts, dict) else None,
                "failed": counts.get("failure") if isinstance(counts, dict) else None,
                "setup_error": counts.get("setup_error") if isinstance(counts, dict) else None,
                "skipped": counts.get("skipped") if isinstance(counts, dict) else None,
            },
            "cases": [
                {
                    "classname": c.get("classname"),
                    "name": c.get("name"),
                    "outcome": c.get("outcome"),
                    "properties": _filter_allowlisted_properties(c.get("properties") or {}),
                }
                for c in (raw_cases if isinstance(raw_cases, list) else [])
                if isinstance(c, dict)
            ],
            "operations": [],
            "session": None,
            "receipt_sha256": None,
            "sampler_attempts": 0,
            "sampler_stopped": [],
            "sampler_errors": [],
        }

        if exit_code is None:
            _add_unique_reason(reasons, "process_timeout")
        elif not _is_strict_int(exit_code):
            _add_unique_reason(reasons, "invalid_exit_code")
        elif exit_code not in (0, 1):
            _add_unique_reason(reasons, f"abnormal_exit_code:{exit_code}")

        recomputed_counts = {"passed": 0, "failure": 0, "setup_error": 0, "skipped": 0}
        valid_cases: list[dict] = []
        if not isinstance(counts, dict):
            _add_unique_reason(reasons, "missing_junit_counts")
        if not isinstance(raw_cases, list):
            _add_unique_reason(reasons, "missing_junit_cases")
        else:
            for case in raw_cases:
                if not isinstance(case, dict) or case.get("outcome") not in valid_junit_outcomes:
                    _add_unique_reason(reasons, "malformed_junit_case")
                    continue
                valid_cases.append(case)
                recomputed_counts[case["outcome"]] += 1
            if isinstance(counts, dict) and (
                set(counts.keys()) != set(recomputed_counts.keys())
                or any(
                    not _is_strict_int(counts.get(k)) or counts.get(k) != recomputed_counts[k]
                    for k in recomputed_counts
                )
            ):
                _add_unique_reason(reasons, "junit_counts_mismatch")

        junit_key_to_ref: dict[tuple[str, str], str] = {}
        junit_outcome_by_ref: dict[str, str] = {}
        junit_identity_clean = False
        if expected_nodes is not None and isinstance(raw_cases, list):
            expected_key_counts: Counter[tuple[str, str]] = Counter()
            for nodeid in expected_nodes:
                key = (_expected_junit_classname(nodeid), nodeid.split("::", 1)[-1])
                expected_key_counts[key] += 1
                junit_key_to_ref[key] = hashlib.sha256(nodeid.encode()).hexdigest()
            missing_classname = any(
                not isinstance(c.get("classname"), str) or not c.get("classname")
                for c in valid_cases
            )
            if missing_classname:
                _add_unique_reason(reasons, "missing_junit_classname")
                expected_names = Counter(name for _, name in expected_key_counts)
                actual_names = Counter(c.get("name") for c in valid_cases)
                if any(cnt > 1 for cnt in actual_names.values()):
                    _add_unique_reason(reasons, "junit_duplicate_nodes")
                if set(expected_names) - set(actual_names):
                    _add_unique_reason(reasons, "junit_missing_expected_nodes")
                if set(actual_names) - set(expected_names):
                    _add_unique_reason(reasons, "junit_unexpected_nodes")
            else:
                actual_key_counts = Counter((c["classname"], c.get("name")) for c in valid_cases)
                if any(cnt > 1 for cnt in actual_key_counts.values()):
                    _add_unique_reason(reasons, "junit_duplicate_nodes")
                if set(expected_key_counts) - set(actual_key_counts):
                    _add_unique_reason(reasons, "junit_missing_expected_nodes")
                if set(actual_key_counts) - set(expected_key_counts):
                    _add_unique_reason(reasons, "junit_unexpected_nodes")
                if actual_key_counts == expected_key_counts:
                    junit_identity_clean = True
                    for c in valid_cases:
                        ref = junit_key_to_ref[(c["classname"], c["name"])]
                        junit_outcome_by_ref[ref] = c["outcome"]
        elif declared_label == "tooling" and isinstance(raw_cases, list) and recomputed_counts["setup_error"] == 0:
            tooling_keys = Counter((c.get("classname"), c.get("name")) for c in valid_cases)
            if any(cnt > 1 for cnt in tooling_keys.values()):
                _add_unique_reason(reasons, "junit_duplicate_nodes")

        receipt_path = output_dir / f"{declared_label}.jsonl"
        receipt_present = receipt_path.exists()
        rows: list[dict] = []
        session_rows: list[dict] = []
        phase_rows: list[dict] = []
        test_rows: list[dict] = []
        recomputed_phase_counts: Counter[str] = Counter()
        call_outcome_by_ref: dict[str, str] = {}
        empty_operation_nodes: list[str] = []

        if not expects_plugin_receipt:
            if receipt_present:
                _add_unique_reason(reasons, "unexpected_probe_receipt")
        else:
            if not receipt_present:
                _add_unique_reason(reasons, "missing_probe_receipt")
            else:
                rec["receipt_sha256"] = _file_sha256(receipt_path)
                parse_failed = False
                for line in receipt_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        parsed = json.loads(line)
                    except Exception:
                        parse_failed = True
                        break
                    if not isinstance(parsed, dict):
                        parse_failed = True
                        break
                    rows.append(parsed)
                if parse_failed:
                    _add_unique_reason(reasons, "malformed_probe_receipt")
                for row in rows:
                    row_type = row.get("type")
                    if row_type == "session":
                        session_rows.append(row)
                    elif row_type == "phase":
                        phase_rows.append(row)
                    elif row_type == "test":
                        test_rows.append(row)
                    else:
                        _add_unique_reason(reasons, "unknown_receipt_record_type")

                if len(session_rows) == 0:
                    _add_unique_reason(reasons, "missing_session_record")
                elif len(session_rows) > 1:
                    _add_unique_reason(reasons, "duplicate_session_record")
                else:
                    rec["session"] = session_rows[0]
                if rows and rows[-1].get("type") != "session":
                    _add_unique_reason(reasons, "session_not_last_record")

                # Validate phase records and cross-check against session.phase_counts and JUnit.
                valid_phase_rows: list[dict] = []
                for prow in phase_rows:
                    p_ref = prow.get("node_ref")
                    p_phase = prow.get("phase")
                    p_outcome = prow.get("outcome")
                    if (
                        not isinstance(p_ref, str)
                        or not p_ref
                        or p_phase not in valid_phases
                        or p_outcome not in valid_phase_outcomes
                    ):
                        _add_unique_reason(reasons, "malformed_phase_record")
                        continue
                    valid_phase_rows.append(prow)
                    recomputed_phase_counts[f"{p_phase}:{p_outcome}"] += 1

                if rec["session"] is not None:
                    session_phase_counts = rec["session"].get("phase_counts")
                    if (
                        not isinstance(session_phase_counts, dict)
                        or dict(recomputed_phase_counts) != session_phase_counts
                    ):
                        _add_unique_reason(reasons, "phase_counts_mismatch")

                phase_node_refs = {r["node_ref"] for r in valid_phase_rows}
                if phase_node_refs - set(expected_node_refs):
                    _add_unique_reason(reasons, "unexpected_phase_nodes")
                if set(expected_node_refs) - phase_node_refs:
                    _add_unique_reason(reasons, "missing_phase_nodes")
                phase_pair_counts = Counter((r["node_ref"], r["phase"]) for r in valid_phase_rows)
                if any(cnt > 1 for cnt in phase_pair_counts.values()):
                    _add_unique_reason(reasons, "duplicate_node_phase")

                phases_by_ref: dict[str, dict[str, str]] = {}
                for r in valid_phase_rows:
                    phases_by_ref.setdefault(r["node_ref"], {})[r["phase"]] = r["outcome"]
                for ref in expected_node_refs:
                    p_map = phases_by_ref.get(ref, {})
                    if "setup" not in p_map or "teardown" not in p_map:
                        _add_unique_reason(reasons, "missing_node_phase")
                    elif p_map["setup"] == "passed" and "call" not in p_map:
                        _add_unique_reason(reasons, "missing_node_phase")
                    if "call" in p_map:
                        call_outcome_by_ref[ref] = p_map["call"]

                if isinstance(counts, dict):
                    if (
                        recomputed_phase_counts.get("call:passed", 0) != counts.get("passed", 0)
                        or recomputed_phase_counts.get("call:failed", 0) != counts.get("failure", 0)
                        or (
                            recomputed_phase_counts.get("setup:failed", 0)
                            + recomputed_phase_counts.get("teardown:failed", 0)
                        )
                        != counts.get("setup_error", 0)
                        or (
                            recomputed_phase_counts.get("setup:skipped", 0)
                            + recomputed_phase_counts.get("call:skipped", 0)
                        )
                        != counts.get("skipped", 0)
                    ):
                        _add_unique_reason(reasons, "junit_phase_counts_mismatch")

                if junit_identity_clean:
                    phase_to_junit = {"passed": "passed", "failed": "failure", "skipped": "skipped"}
                    for ref, p_call_outcome in call_outcome_by_ref.items():
                        if junit_outcome_by_ref.get(ref) != phase_to_junit[p_call_outcome]:
                            _add_unique_reason(reasons, "junit_phase_outcome_mismatch")

                # Validate every test record (node_ref uniqueness, settings, sampler, operations).
                test_ref_counts: Counter[str] = Counter()
                for r in test_rows:
                    t_ref = r.get("node_ref")
                    if not isinstance(t_ref, str) or not t_ref:
                        _add_unique_reason(reasons, "malformed_test_record")
                        continue
                    test_ref_counts[t_ref] += 1

                    settings = r.get("settings")
                    if not isinstance(settings, dict):
                        _add_unique_reason(reasons, "missing_receipt_settings")
                    else:
                        s_delay = settings.get("delay_ms")
                        if not _is_finite_number(s_delay) or float(s_delay) != float(spec["delay_ms"]):
                            _add_unique_reason(reasons, "receipt_delay_mismatch")
                        if settings.get("sampler") != spec["sampler"]:
                            _add_unique_reason(reasons, "receipt_sampler_mismatch")
                        s_sample = settings.get("sample_ms")
                        if not _is_finite_number(s_sample) or not (1 <= float(s_sample) <= 1000):
                            _add_unique_reason(reasons, "receipt_sample_ms_invalid")

                    sampler_obj = r.get("sampler")
                    if not isinstance(sampler_obj, dict):
                        _add_unique_reason(reasons, "missing_sampler_record")
                        rec["sampler_stopped"].append(False)
                        sampler_stop_failures += 1
                    else:
                        if sampler_obj.get("mode") != spec["sampler"]:
                            _add_unique_reason(reasons, "receipt_sampler_mode_mismatch")
                        attempts = sampler_obj.get("attempts")
                        errors = sampler_obj.get("errors")
                        stopped = sampler_obj.get("stopped")
                        if not _is_strict_int(attempts) or attempts < 0 or not isinstance(errors, list):
                            _add_unique_reason(reasons, "malformed_sampler_record")
                        else:
                            rec["sampler_attempts"] += attempts
                            rec["sampler_errors"].extend(errors)
                            if spec["sampler"] == "off" and (attempts != 0 or errors):
                                _add_unique_reason(reasons, "sampler_off_activity")
                        stopped_ok = stopped is True
                        rec["sampler_stopped"].append(stopped_ok)
                        if not stopped_ok:
                            sampler_stop_failures += 1
                            _add_unique_reason(reasons, "sampler_stop_failure")

                    raw_ops = r.get("operations")
                    if not isinstance(raw_ops, list):
                        _add_unique_reason(reasons, "malformed_operation_record")
                        continue
                    seen_op_ids: set[int] = set()
                    valid_ops: list[dict] = []
                    for op in raw_ops:
                        if not isinstance(op, dict):
                            _add_unique_reason(reasons, "malformed_operation_record")
                            continue
                        op_id = op.get("id")
                        op_parent = op.get("parent")
                        op_phase = op.get("phase")
                        op_kind = op.get("kind")
                        if (
                            not _is_strict_int(op_id)
                            or op_id <= 0
                            or op_id in seen_op_ids
                            or (op_parent is not None and op_parent not in seen_op_ids)
                            or op_phase not in valid_phases
                            or op_kind not in valid_op_kinds
                        ):
                            _add_unique_reason(reasons, "malformed_operation_record")
                            continue
                        seen_op_ids.add(op_id)
                        valid_ops.append(op)

                    nodeid = expected_node_refs.get(t_ref)
                    node = (nodeid or t_ref).split("::")[-1]
                    call_ops = [op for op in valid_ops if op["phase"] == "call"]
                    if (
                        nodeid is not None
                        and nodeid not in zero_operation_nodes
                        and call_outcome_by_ref.get(t_ref) in {"passed", "failed"}
                    ):
                        if not call_ops:
                            _add_unique_reason(reasons, f"empty_call_operations:{node}")
                            empty_operation_nodes.append(nodeid)
                        else:
                            required_kinds = NODE_REQUIRED_CALL_KINDS.get(nodeid, frozenset())
                            observed_kinds = {op["kind"] for op in call_ops}
                            if required_kinds and not required_kinds.issubset(observed_kinds):
                                _add_unique_reason(reasons, f"missing_expected_operation_kind:{node}")

                    for op in call_ops:
                        waits: dict[str, int] = {}
                        for q in op["queries"]:
                            st = q["wait"]["status"]
                            waits[st] = waits.get(st, 0) + 1
                        budgets = []
                        for b in op.get("budgets") or []:
                            ext = b["monotonic_deadline_ms"] - b["initial_monotonic_deadline_ms"]
                            bounds = [
                                b["initial_monotonic_deadline_ms"] - b["init_end_ms"],
                                b["initial_monotonic_deadline_ms"] - b["init_start_ms"],
                            ]
                            if abs(ext) > 0.001 or bounds[1] < 749.999 or bounds[0] > 750.001:
                                budget_violations += 1
                            budgets.append({
                                "class": b["class"],
                                "init_start_ms": round(b["init_start_ms"], 3),
                                "init_end_ms": round(b["init_end_ms"], 3),
                                "initial_monotonic_deadline_ms": round(b["initial_monotonic_deadline_ms"], 3),
                                "monotonic_deadline_ms": round(b["monotonic_deadline_ms"], 3),
                                "sql_deadline_shortened_ms": (
                                    round(b["sql_deadline_shortened_ms"], 3)
                                    if b["sql_deadline_shortened_ms"] is not None
                                    else None
                                ),
                                "root_ms_bounds": [round(bounds[0], 3), round(bounds[1], 3)],
                                "extended_ms": round(ext, 3),
                            })
                        if (
                            op.get("budgets")
                            and op.get("end_ms") is not None
                            and op.get("root_remaining_end_ms") is not None
                        ):
                            md = op["budgets"][0]["monotonic_deadline_ms"]
                            if abs((op["end_ms"] + op["root_remaining_end_ms"]) - md) > 0.01:
                                boundary_violations += 1
                        stages = []
                        for t in op["stages"]:
                            if (
                                op.get("budgets")
                                and t.get("end_ms") is not None
                                and t.get("root_remaining_end_ms") is not None
                            ):
                                md = op["budgets"][0]["monotonic_deadline_ms"]
                                if abs((t["end_ms"] + t["root_remaining_end_ms"]) - md) > 0.01:
                                    boundary_violations += 1
                            stages.append({
                                "id": t["id"],
                                "parent": t["parent"],
                                "name": t["name"],
                                "sql_count": t["sql_count"],
                                "incomplete_sql_count": t["incomplete_sql_count"],
                                "deadline_sql_count": t["deadline_sql_count"],
                                "injected_ms": round(t["injected_ms"], 2),
                                "execute_ms": round(t["execute_ms"], 2),
                                "observer_ms": round(t["observer_ms"], 2),
                                "total_ms": (
                                    round(t["end_ms"] - t["start_ms"], 2) if t["end_ms"] is not None else None
                                ),
                                "root_remaining_end_ms": (
                                    round(t["root_remaining_end_ms"], 2)
                                    if t.get("root_remaining_end_ms") is not None
                                    else None
                                ),
                                "error": t["error"],
                            })
                        longest = max(
                            (
                                {
                                    "execute_ms": round(q["execute_ms"], 2),
                                    "wait": q["wait"]["status"],
                                    "lock_wait_ms": None,
                                    "error": q["error"],
                                }
                                for q in op["queries"]
                                if q["execute_ms"] is not None
                            ),
                            key=lambda x: x["execute_ms"],
                            default=None,
                        )
                        rec["operations"].append({
                            "node_ref": t_ref,
                            "node": node,
                            "operation_id": op["id"],
                            "kind": op["kind"],
                            "sql_count": op["sql_count"],
                            "incomplete_sql_count": op["incomplete_sql_count"],
                            "deadline_sql_count": op["deadline_sql_count"],
                            "injected_ms": round(op["injected_ms"], 2),
                            "execute_ms": round(op["execute_ms"], 2),
                            "observer_ms": round(op["observer_ms"], 2),
                            "total_ms": (
                                round(op["end_ms"] - op["start_ms"], 2) if op["end_ms"] is not None else None
                            ),
                            "root_remaining_end_ms": (
                                round(op["root_remaining_end_ms"], 2)
                                if op.get("root_remaining_end_ms") is not None
                                else None
                            ),
                            "parser_enqueue_attempted": op["parser_enqueue_attempted"],
                            "parser_enqueue_completed": op["parser_enqueue_completed"],
                            "error": op["error"],
                            "wait_counts": waits,
                            "query_errors": [q["error"] for q in op["queries"] if q["error"]],
                            "longest_execute": longest,
                            "budgets": budgets,
                            "stages": stages,
                        })

                if any(cnt > 1 for cnt in test_ref_counts.values()):
                    _add_unique_reason(reasons, "duplicate_test_nodes")
                if set(test_ref_counts) - set(expected_node_refs):
                    _add_unique_reason(reasons, "unexpected_test_nodes")
                if set(expected_node_refs) - set(test_ref_counts):
                    _add_unique_reason(reasons, "missing_test_nodes")

        session_exit_matches_process = (
            rec["session"] is not None
            and _is_strict_int(rec["session"].get("exitstatus"))
            and rec["session"].get("exitstatus") == exit_code
        )
        if expects_plugin_receipt and rec["session"] is not None and not session_exit_matches_process:
            _add_unique_reason(reasons, "session_exit_mismatch")

        if expects_plugin_receipt and rec["session"] is not None:
            effective_calls = (
                int(recomputed_phase_counts.get("call:passed", 0))
                + int(recomputed_phase_counts.get("call:failed", 0))
            )
            setup_errors = int(recomputed_phase_counts.get("setup:failed", 0))
            teardown_errors = int(recomputed_phase_counts.get("teardown:failed", 0))
            skipped = max(
                int(recomputed_phase_counts.get("setup:skipped", 0))
                + int(recomputed_phase_counts.get("call:skipped", 0)),
                int((counts or {}).get("skipped", 0)) if isinstance(counts, dict) else 0,
            )
        elif isinstance(counts, dict):
            effective_calls = int(counts.get("passed", 0) or 0) + int(counts.get("failure", 0) or 0)
            setup_errors = int(counts.get("setup_error", 0) or 0)
            teardown_errors = 0
            skipped = int(counts.get("skipped", 0) or 0)
        else:
            effective_calls = 0
            setup_errors = 0
            teardown_errors = 0
            skipped = 0

        if isinstance(counts, dict) and exit_code in (0, 1):
            has_failure = (
                (counts.get("failure", 0) or 0) > 0
                or (counts.get("setup_error", 0) or 0) > 0
                or teardown_errors > 0
            )
            if exit_code == 0 and has_failure:
                _add_unique_reason(reasons, "exit_code_junit_mismatch")
            elif exit_code == 1 and not has_failure:
                _add_unique_reason(reasons, "nonzero_exit_without_test_failure")

        if expects_plugin_receipt and not rec["sampler_stopped"] and effective_calls > 0:
            _add_unique_reason(reasons, "sampler_stop_failure")

        if teardown_errors > 0:
            _add_unique_reason(reasons, f"teardown_errors:{teardown_errors}")

        if expected_calls is not None:
            if effective_calls == 0 and setup_errors > 0:
                _add_unique_reason(reasons, "all_setup_errors")
            elif effective_calls < expected_calls:
                _add_unique_reason(reasons, f"partial_calls:{effective_calls}/{expected_calls}")
            elif effective_calls > expected_calls:
                _add_unique_reason(reasons, f"excess_calls:{effective_calls}/{expected_calls}")
            if setup_errors > 0 and "all_setup_errors" not in reasons:
                _add_unique_reason(reasons, f"setup_errors:{setup_errors}")
            if skipped > 0:
                _add_unique_reason(reasons, f"skipped_cases:{skipped}")
        else:
            if effective_calls == 0 and setup_errors > 0:
                _add_unique_reason(reasons, "all_setup_errors")
            elif effective_calls == 0:
                _add_unique_reason(reasons, "no_effective_calls")
            if setup_errors > 0 and "all_setup_errors" not in reasons:
                _add_unique_reason(reasons, f"setup_errors:{setup_errors}")
            if skipped > 0:
                _add_unique_reason(reasons, f"skipped_cases:{skipped}")

        if identity_mismatch:
            identity_mismatch_labels.append(declared_label)

        rec["sampling"] = {
            "expected_calls": expected_calls,
            "effective_calls": effective_calls,
            "setup_errors": setup_errors,
            "teardown_errors": teardown_errors,
            "skipped": skipped,
            "receipt_expected": expects_plugin_receipt,
            "receipt_present": receipt_present,
            "session_exit_matches_process": session_exit_matches_process if expects_plugin_receipt else None,
            "call_operations": len(rec["operations"]),
            "empty_operation_nodes": empty_operation_nodes,
            "complete": len(reasons) == 0,
            "reasons": reasons,
        }
        runs.append(rec)

    duplicate_labels = sorted(label for label, count in actual_label_counts.items() if count > 1)
    if duplicate_labels:
        dup_set = set(duplicate_labels)
        for rec in runs:
            actual_label = rec["actual_label"]
            if actual_label in dup_set:
                _add_unique_reason(rec["sampling"]["reasons"], f"duplicate_actual_label:{actual_label}")
                rec["sampling"]["complete"] = False
                if rec["declared_label"] not in identity_mismatch_labels:
                    identity_mismatch_labels.append(rec["declared_label"])

    executed_labels = [r["declared_label"] for r in runs]
    unselected_matrix_labels = [label for label in SUMMARY_ORDER if label not in selected_labels]
    incomplete_labels = [r["declared_label"] for r in runs if not r["sampling"]["complete"]]
    all_setup_error_labels = [
        r["declared_label"] for r in runs if "all_setup_errors" in r["sampling"]["reasons"]
    ]
    partial_call_labels = [
        r["declared_label"]
        for r in runs
        if any(reason.startswith("partial_calls:") for reason in r["sampling"]["reasons"])
    ]
    by_label = {r["declared_label"]: r["test_exit"]["exit_code"] for r in runs}
    test_exit_summary = {
        "all_zero": bool(runs) and all(r["test_exit"]["exit_code"] == 0 for r in runs),
        "nonzero_labels": [r["declared_label"] for r in runs if r["test_exit"]["exit_code"] != 0],
        "by_label": by_label,
    }
    audit = {
        "budget_violations": budget_violations,
        "boundary_violations": boundary_violations,
        "sampler_stop_failures": sampler_stop_failures,
        "meta_errors": meta_errors,
        "forbidden_hits": [],
    }
    audit_clean = (
        budget_violations == 0
        and boundary_violations == 0
        and sampler_stop_failures == 0
        and not meta_errors
    )
    selected_scope_complete = (
        not missing_labels
        and not incomplete_labels
        and not duplicate_labels
        and not identity_mismatch_labels
        and len(runs) == len(selected_labels)
        and len(by_label) == len(runs)
        and audit_clean
    )
    full_matrix_complete = (
        run_scope == "full"
        and len(selected_labels) == len(SUMMARY_ORDER)
        and len(runs) == len(SUMMARY_ORDER)
        and len({r["actual_label"] for r in runs if isinstance(r["actual_label"], str)}) == len(SUMMARY_ORDER)
        and selected_scope_complete
    )

    summary = {
        **(meta if isinstance(meta, dict) else {}),
        "run_scope": run_scope,
        "selected_labels": selected_labels,
        "executed_labels": executed_labels,
        "missing_labels": missing_labels,
        "unselected_matrix_labels": unselected_matrix_labels,
        "test_exit_summary": test_exit_summary,
        "sampling_completeness": {
            "run_scope": run_scope,
            "full_matrix_complete": full_matrix_complete,
            "selected_scope_complete": selected_scope_complete,
            "missing_labels": missing_labels,
            "incomplete_labels": incomplete_labels,
            "duplicate_labels": duplicate_labels,
            "identity_mismatch_labels": identity_mismatch_labels,
            "all_setup_error_labels": all_setup_error_labels,
            "partial_call_labels": partial_call_labels,
            "audit_clean": audit_clean,
        },
        "audit": audit,
        "runs": runs,
    }
    dest = output_dir / "deidentified-summary.json"
    if dest.exists():
        raise SystemExit(f"Refusing to overwrite existing summary: {dest}")
    with dest.open("x", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, indent=2))
    forbidden_hits = _scan_forbidden_tokens(output_dir)
    if forbidden_hits:
        summary["audit"]["forbidden_hits"] = forbidden_hits
        summary["sampling_completeness"]["audit_clean"] = False
        summary["sampling_completeness"]["selected_scope_complete"] = False
        summary["sampling_completeness"]["full_matrix_complete"] = False
        dest.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def run_matrix_cli(argv: list[str] | None = None) -> int:
    """Portable serial PG16 matrix runner backed by the checked-in rollback harness."""
    parser = argparse.ArgumentParser(
        description="Run the serial PG16 native parser admission timing matrix into a brand-new directory."
    )
    parser.add_argument("--output-dir", required=True, help="Brand-new directory (must not exist)")
    parser.add_argument("--dsn", help="Isolated PG16 DSN (required unless --summarize-only)")
    parser.add_argument("--repo", default=str(ROOT), help="Worktree root at exact submission HEAD")
    parser.add_argument("--archive-root", help="Directory for baseline/candidate archives and rollback harness")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter (default: sys.executable)")
    parser.add_argument("--max-cpu-psi", type=float, default=None, help="Optional CPU pressure avg10 quiet gate")
    parser.add_argument("--wait-quiet-seconds", type=float, default=1800.0, help="Max wait for quiet CPU gate")
    parser.add_argument("--summarize-only", action="store_true", help="Only summarize an existing output dir")
    parser.add_argument("labels", nargs="*", help="Optional subset of matrix labels to execute")
    args = parser.parse_args(argv)

    run_scope, selected_labels = _resolve_selected_labels(args.labels)
    out = Path(args.output_dir)
    if args.summarize_only:
        summary = summarize_matrix_run(out, expected_labels=args.labels or None)
        print("run_scope:", summary["run_scope"], flush=True)
        print("summary_sha256:", _file_sha256(out / "deidentified-summary.json"), flush=True)
        print("test_exit_summary:", json.dumps(summary["test_exit_summary"]), flush=True)
        print("sampling_completeness:", json.dumps(summary["sampling_completeness"]), flush=True)
        print("audit:", json.dumps(summary["audit"]), flush=True)
        return 0 if summary["sampling_completeness"]["selected_scope_complete"] else 1

    if out.exists():
        raise SystemExit(f"Refusing to reuse existing output directory: {out}")
    if not args.dsn:
        raise SystemExit("--dsn is required unless --summarize-only is set")
    if not args.archive_root:
        raise SystemExit("--archive-root is required unless --summarize-only is set")

    out.mkdir(parents=True, exist_ok=False)
    repo = Path(args.repo).resolve()
    archive_root = Path(args.archive_root).resolve()
    py = args.python

    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    tooling_test_sha = _file_sha256(repo / "tests/tooling/test_native_intake_parser_timing.py")
    prepared = prepare_matrix_archives(repo, archive_root)
    expected_probe_sha = prepared["probe_sha256"]

    ver_out = subprocess.check_output(
        [
            py,
            "-c",
            (
                "import psycopg, sys; "
                "c = psycopg.connect(sys.argv[1], connect_timeout=5); "
                "print(c.execute('SHOW server_version_num').fetchone()[0]); "
                "c.close()"
            ),
            args.dsn,
        ],
        text=True,
    ).strip()
    pg_version_num = int(ver_out)
    if not (160000 <= pg_version_num < 170000):
        raise SystemExit(f"Expected isolated PostgreSQL 16, got server_version_num={pg_version_num}")

    meta = {
        "head": head,
        "baseline_sha": BASELINE_SHA,
        "candidate_sha": CANDIDATE_SHA,
        "probe_sha256": expected_probe_sha,
        "tooling_test_sha256": tooling_test_sha,
        "rollback_harness_sha256": prepared["rollback_harness_sha256"],
        "pg_server_version_num": pg_version_num,
        "run_scope": run_scope,
        "selected_labels": selected_labels,
    }
    with (out / "run-meta.json").open("x", encoding="utf-8") as fh:
        fh.write(json.dumps(meta, indent=2))
    print(f"Verified meta: {json.dumps(meta)}", flush=True)

    variants = {"baseline": BASELINE_SHA, "candidate": CANDIDATE_SHA}

    def execute_group(spec):
        label = spec["label"]
        variant = spec["variant"]
        delay = spec["delay_ms"]
        plugin = spec["expects_plugin_receipt"]
        sampler = spec["sampler"]
        if label == "baseline-4ms-rollback":
            nodes = [
                f"{archive_root / 'test_baseline_4ms_rollback.py'}::"
                "test_baseline_key_after_enqueue_deadline_expiry_persisted_unchanged"
            ]
            extra_args = [
                "-c",
                str(archive_root / "baseline/pyproject.toml"),
                f"--rootdir={archive_root}",
            ]
        elif spec["expected_nodes"] is not None:
            nodes = list(spec["expected_nodes"])
            extra_args = []
        else:
            nodes = [TOOLING_TARGET_NODE]
            extra_args = []
        cwd = archive_root / variant if variant else repo
        xml = out / f"{label}.xml"
        jsonl = out / f"{label}.jsonl"
        log_path = out / f"{label}.log"
        exit_json = out / f"{label}-exit.json"
        for artifact in (xml, jsonl, log_path, exit_json):
            if artifact.exists():
                raise RuntimeError(f"Refusing to overwrite existing output artifact: {artifact}")
        waited = wait_for_quiet_cpu(args.max_cpu_psi, args.wait_quiet_seconds)
        cmd = [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=legacy", f"--junitxml={xml}"]
        if extra_args:
            cmd.extend(extra_args)
        if plugin:
            cmd += [
                "-p",
                "tests.support.native_intake_parser_timing",
                f"--parser-timing-output={jsonl}",
                f"--parser-timing-delay-ms={delay}",
                f"--parser-timing-sampler={sampler}",
            ]
        cmd += nodes
        env = {
            **os.environ,
            "INTAKE_TEST_DATABASE_URL": args.dsn,
            "PYTHONPATH": str(cwd),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cpu0, psi0 = _read_cpu_ticks(), _cpu_pressure_total()
        load, start = os.getloadavg(), time.monotonic()
        with log_path.open("x", encoding="utf-8") as log:
            try:
                rc = subprocess.run(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=1500).returncode
            except subprocess.TimeoutExpired:
                rc = None
        elapsed = max(0.001, time.monotonic() - start)
        psi1 = _cpu_pressure_total()
        psi_pct = round((psi1 - psi0) / 1e4 / elapsed, 1) if psi0 is not None and psi1 is not None else None
        rec = {
            "label": label,
            "head": head,
            "probe_sha256": _probe_sha256(cwd),
            "tooling_test_sha256": tooling_test_sha if variant is None else None,
            "niceness": os.nice(0),
            "source": variants.get(variant, head),
            "delay_ms": delay,
            "sampler": sampler if plugin else "not_loaded",
            "command": cmd,
            "exit_code": rc,
            "elapsed_seconds": round(elapsed, 3),
            "waited_for_quiet_seconds": waited,
            "host_cpu_busy_percent": _cpu_busy_percent(cpu0, _read_cpu_ticks()),
            "cpu_pressure_some_percent": psi_pct,
            "load_before": load,
            "load_after": os.getloadavg(),
            "node_refs": _expected_node_refs_for_spec(spec),
        }
        if xml.exists():
            tree = ET.parse(xml)
            cases = []
            for c in tree.iter("testcase"):
                outcome = next(
                    (
                        o
                        for t, o in (("error", "setup_error"), ("failure", "failure"), ("skipped", "skipped"))
                        if c.find(t) is not None
                    ),
                    "passed",
                )
                props = {p.attrib["name"]: p.attrib.get("value") for p in c.findall("./properties/property")}
                cases.append({
                    "classname": c.attrib.get("classname"),
                    "name": c.attrib["name"],
                    "outcome": outcome,
                    "properties": props,
                })
            rec["cases"] = cases
            rec["counts"] = {
                k: sum(c["outcome"] == k for c in cases)
                for k in ("passed", "failure", "setup_error", "skipped")
            }
        with exit_json.open("x", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, indent=2))
        print(
            f"{label}: exit={rc} pressure={psi_pct}% waited={waited}s "
            f"counts={rec.get('counts')} elapsed={elapsed:.1f}s load={load[0]:.1f} "
            f"hostcpu={rec['host_cpu_busy_percent']}%",
            flush=True,
        )

    selected_set = set(selected_labels)
    aborted_for_pressure = False
    for spec in MATRIX_GROUP_SPECS:
        label = spec["label"]
        if label not in selected_set:
            continue
        try:
            execute_group(spec)
        except TimeoutError as exc:
            psi_path = Path("/proc/pressure/cpu")
            psi_line = psi_path.read_text(encoding="utf-8").splitlines()[0] if psi_path.is_file() else None
            abort_receipt = {
                "label": label,
                "max_cpu_psi": args.max_cpu_psi,
                "wait_quiet_seconds": args.wait_quiet_seconds,
                "cpu_pressure_line": psi_line,
                "loadavg": [round(x, 2) for x in os.getloadavg()],
                "error_class": type(exc).__name__,
            }
            with (out / "host-pressure-abort.json").open("x", encoding="utf-8") as fh:
                fh.write(json.dumps(abort_receipt, indent=2))
            aborted_for_pressure = True
            print(
                f"HOST_PRESSURE_ABORT: label={label} max_cpu_psi={args.max_cpu_psi} "
                f"error_class={type(exc).__name__}",
                flush=True,
            )
            break

    summary = summarize_matrix_run(out)
    print("run_scope:", summary["run_scope"], flush=True)
    print("summary_sha256:", _file_sha256(out / "deidentified-summary.json"), flush=True)
    print("test_exit_summary:", json.dumps(summary["test_exit_summary"]), flush=True)
    print("sampling_completeness:", json.dumps(summary["sampling_completeness"]), flush=True)
    print("audit:", json.dumps(summary["audit"]), flush=True)
    completeness = summary["sampling_completeness"]
    if not aborted_for_pressure and completeness["full_matrix_complete"]:
        print("MATRIX_FULL_COMPLETE", flush=True)
        return 0
    if not aborted_for_pressure and run_scope == "partial" and completeness["selected_scope_complete"]:
        print("MATRIX_PARTIAL_COMPLETE", flush=True)
        return 0
    print("MATRIX_INCOMPLETE", flush=True)
    return 1


def test_matrix_runner_has_no_hardcoded_host_paths_and_valid_rollback_harness():
    assert BASELINE_SHA == "b0c385360760ced4fee41853db00d540374107c0"
    assert CANDIDATE_SHA == "855efe4e384fbf9ce32951b5607ca2074353fb89"
    ast.parse(BASELINE_4MS_ROLLBACK_HARNESS)
    assert "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED" in BASELINE_4MS_ROLLBACK_HARNESS
    assert "persisted(case) == original" in BASELINE_4MS_ROLLBACK_HARNESS
    forbidden_host_markers = ("/" "home" "/", "/.venv/")
    for source in (
        BASELINE_4MS_ROLLBACK_HARNESS,
        inspect.getsource(prepare_matrix_archives),
        inspect.getsource(run_matrix_cli),
    ):
        for marker in forbidden_host_markers:
            assert marker not in source


def test_matrix_runner_refuses_existing_output_directory(tmp_path):
    marker = tmp_path / "existing.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit, match="Refusing to reuse existing output directory"):
        run_matrix_cli([
            "--output-dir",
            str(tmp_path),
            "--dsn",
            "postgresql://postgres@127.0.0.1:5432/postgres",
            "--archive-root",
            str(tmp_path / "archives"),
        ])
    assert marker.read_text(encoding="utf-8") == "keep"


def _write_synthetic_meta(
    directory: Path,
    *,
    run_scope: str | None = None,
    selected_labels: list[str] | None = None,
) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    meta = {
        "head": "deadbeef",
        "baseline_sha": BASELINE_SHA,
        "candidate_sha": CANDIDATE_SHA,
        "probe_sha256": "a" * 64,
        "tooling_test_sha256": "b" * 64,
        "rollback_harness_sha256": "c" * 64,
        "pg_server_version_num": 160009,
    }
    if run_scope is not None:
        meta["run_scope"] = run_scope
    if selected_labels is not None:
        meta["selected_labels"] = selected_labels
    (directory / "run-meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return meta


def _make_synthetic_operation(op_id: int, kind: str, phase: str = "call", parent: int | None = None) -> dict:
    return {
        "id": op_id,
        "kind": kind,
        "phase": phase,
        "parent": parent,
        "start_ms": 10.0,
        "end_ms": 20.0,
        "root_remaining_end_ms": None,
        "queries": [],
        "stages": [],
        "budgets": [],
        "error": None,
        "parser_enqueue_attempted": kind == "parser_admit",
        "parser_enqueue_completed": False,
        "sql_count": 0,
        "incomplete_sql_count": 0,
        "deadline_sql_count": 0,
        "injected_ms": 0.0,
        "execute_ms": 0.0,
        "observer_ms": 0.0,
    }


def _write_synthetic_group(
    directory: Path,
    label: str,
    *,
    actual_label: str | None = None,
    head: str = "deadbeef",
    source: str | None = None,
    probe_sha256: str = "a" * 64,
    tooling_test_sha256: str | None = None,
    delay_ms: float | None = None,
    sampler: str | None = None,
    exit_code: int | None = 0,
    passed: int = 0,
    failed: int = 0,
    setup_error: int = 0,
    skipped: int = 0,
    teardown_error: int = 0,
    sampler_stopped: list[bool] | None = None,
    sampler_attempts: int | None = None,
    sampler_errors: list[dict] | None = None,
    sampler_mode: str | None = None,
    receipt_delay_ms: float | None = None,
    receipt_sampler: str | None = None,
    receipt_sample_ms: float = 10.0,
    properties: dict | None = None,
    extra_jsonl_field: dict | None = None,
    write_receipt: bool | None = None,
    write_session: bool = True,
    extra_session: bool = False,
    trailing_after_session: bool = False,
    session_exitstatus: int | None = None,
    session_phase_counts: dict | None = None,
    node_ref: str | None = None,
    nodes: list[str] | tuple[str, ...] | None = None,
    node_refs_override: dict[str, str] | None = None,
    cases_override: list[dict] | None = None,
    counts_override: dict | None = None,
    operations_by_node: dict[str, list[dict]] | None = None,
) -> None:
    spec = MATRIX_GROUP_BY_LABEL[label]
    expected_source = (
        BASELINE_SHA
        if spec["variant"] == "baseline"
        else (CANDIDATE_SHA if spec["variant"] == "candidate" else head)
    )
    resolved_source = expected_source if source is None else source
    resolved_delay = spec["delay_ms"] if delay_ms is None else delay_ms
    resolved_sampler = spec["sampler"] if sampler is None else sampler
    resolved_tooling_sha = (
        ("b" * 64 if label == "tooling" else None)
        if tooling_test_sha256 is None
        else tooling_test_sha256
    )

    total_outcomes = passed + failed + setup_error + skipped
    if nodes is not None:
        selected_nodes = list(nodes)
    elif node_ref is not None and spec["expected_nodes"] is not None:
        selected_nodes = [spec["expected_nodes"][0]] * max(1, total_outcomes)
    elif spec["expected_nodes"] is not None:
        selected_nodes = list(spec["expected_nodes"])
    else:
        count = max(1, total_outcomes)
        selected_nodes = [f"{TOOLING_TARGET_NODE}::test_tooling_{idx}" for idx in range(count)]

    if node_refs_override is not None:
        node_refs_map = node_refs_override
    elif node_ref is not None:
        node_refs_map = {node_ref: selected_nodes[0]}
    else:
        node_refs_map = _expected_node_refs_for_spec(spec)

    # Assign outcomes across selected_nodes in deterministic order.
    outcomes: list[str] = (
        ["passed"] * passed
        + ["failure"] * failed
        + ["setup_error"] * setup_error
        + ["skipped"] * skipped
    )
    while len(outcomes) < len(selected_nodes):
        outcomes.append("passed")

    def _node_ref_for(nodeid: str) -> str:
        return node_ref if node_ref is not None else hashlib.sha256(nodeid.encode()).hexdigest()

    if cases_override is not None:
        cases = cases_override
    else:
        cases = []
        for idx, nodeid in enumerate(selected_nodes):
            outcome = outcomes[idx]
            cases.append({
                "classname": _expected_junit_classname(nodeid),
                "name": nodeid.split("::", 1)[-1],
                "outcome": outcome,
                "properties": properties or {} if idx == 0 else {},
            })

    if counts_override is not None:
        counts = counts_override
    else:
        counts = {
            "passed": passed,
            "failure": failed,
            "setup_error": setup_error,
            "skipped": skipped,
        }

    exit_record = {
        "label": label if actual_label is None else actual_label,
        "head": head,
        "source": resolved_source,
        "probe_sha256": probe_sha256,
        "tooling_test_sha256": resolved_tooling_sha,
        "delay_ms": resolved_delay,
        "sampler": resolved_sampler,
        "exit_code": exit_code,
        "elapsed_seconds": 1.0,
        "waited_for_quiet_seconds": 0.0,
        "host_cpu_busy_percent": 20.0,
        "cpu_pressure_some_percent": 5.0,
        "load_before": [1.0, 1.0, 1.0],
        "load_after": [1.0, 1.0, 1.0],
        "node_refs": node_refs_map,
        "counts": counts,
        "cases": cases,
    }
    (directory / f"{label}-exit.json").write_text(json.dumps(exit_record), encoding="utf-8")

    should_write_receipt = spec["expects_plugin_receipt"] if write_receipt is None else write_receipt
    if not should_write_receipt:
        return

    phase_lines: list[str] = []
    test_lines: list[str] = []
    phase_counts: Counter[str] = Counter()
    r_delay = resolved_delay if receipt_delay_ms is None else receipt_delay_ms
    r_sampler = resolved_sampler if receipt_sampler is None else receipt_sampler
    r_mode = r_sampler if sampler_mode is None else sampler_mode
    default_attempts = 0 if r_sampler == "off" else 1
    r_attempts = default_attempts if sampler_attempts is None else sampler_attempts
    r_errors = [] if sampler_errors is None else sampler_errors

    for idx, nodeid in enumerate(selected_nodes):
        outcome = outcomes[idx] if idx < len(outcomes) else "passed"
        ref = _node_ref_for(nodeid)
        if outcome == "setup_error":
            if teardown_error > 0 and idx == len(selected_nodes) - 1:
                phases = [("setup", "passed"), ("call", "passed"), ("teardown", "failed")]
            else:
                phases = [("setup", "failed"), ("teardown", "passed")]
        elif outcome == "skipped":
            phases = [("setup", "skipped"), ("teardown", "passed")]
        elif outcome == "failure":
            phases = [("setup", "passed"), ("call", "failed"), ("teardown", "passed")]
        else:
            phases = [("setup", "passed"), ("call", "passed"), ("teardown", "passed")]

        for phase_name, phase_outcome in phases:
            phase_counts[f"{phase_name}:{phase_outcome}"] += 1
            phase_lines.append(
                json.dumps({
                    "type": "phase",
                    "node_ref": ref,
                    "phase": phase_name,
                    "outcome": phase_outcome,
                    "duration_ms": 1.0,
                })
            )

        if operations_by_node is not None and nodeid in operations_by_node:
            ops = operations_by_node[nodeid]
        elif any(p == "call" for p, _ in phases) and nodeid not in spec["zero_operation_nodes"]:
            req_kinds = sorted(NODE_REQUIRED_CALL_KINDS.get(nodeid, frozenset()))
            ops = [
                _make_synthetic_operation(op_idx + 1, kind, phase="call")
                for op_idx, kind in enumerate(req_kinds)
            ]
        else:
            ops = []

        stopped = sampler_stopped[idx] if sampler_stopped is not None and idx < len(sampler_stopped) else True
        row = {
            "type": "test",
            "node_ref": ref,
            "settings": {
                "delay_ms": r_delay,
                "sample_ms": receipt_sample_ms,
                "sampler": r_sampler,
            },
            "operations": ops,
            "sampler": {
                "mode": r_mode,
                "attempts": r_attempts,
                "query_ms": 0.0,
                "stopped": stopped,
                "errors": list(r_errors),
            },
        }
        if idx == 0 and extra_jsonl_field:
            row.update(extra_jsonl_field)
        test_lines.append(json.dumps(row))

    lines = phase_lines + test_lines
    if write_session:
        session_row = {
            "type": "session",
            "exitstatus": exit_code if session_exitstatus is None else session_exitstatus,
            "phase_counts": dict(phase_counts) if session_phase_counts is None else session_phase_counts,
        }
        lines.append(json.dumps(session_row))
        if extra_session:
            lines.append(json.dumps(session_row))
        if trailing_after_session:
            lines.append(json.dumps({"type": "phase", "node_ref": "trailing", "phase": "teardown", "outcome": "passed"}))
    (directory / f"{label}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_matrix_summary_enforces_allowlist_and_forbidden_token_audit(tmp_path):
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["candidate-controls"])
    raw_props = {
        "parser_engineering_database": '{"name": "oday_native_parser_p_123", "oid": 99}',
        "parser_normal_close_observations": '[{"sessions": [{"pid": 42}]}]',
        "parser_normal_close_drain_seconds": "0.123",
        "baseline_fault_reached": "[]",
        "baseline_raised_is_deadline": "True",
        "baseline_rollback_unchanged": "True",
        "parser_admission_lock_wait": json.dumps({
            "duration_ms": 744.5,
            "sqlstate": "57014",
            "dsn": "postgresql://postgres@127.0.0.1:5432/postgres",
            "pid": 42,
        }),
    }
    _write_synthetic_group(
        tmp_path,
        "candidate-controls",
        exit_code=1,
        passed=2,
        failed=1,
        setup_error=0,
        skipped=0,
        sampler_stopped=[True, True, True],
        properties=raw_props,
    )
    summary = summarize_matrix_run(tmp_path)
    assert summary["run_scope"] == "partial"
    assert summary["selected_labels"] == ["candidate-controls"]
    assert summary["sampling_completeness"]["selected_scope_complete"] is True
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["audit"] == {
        "budget_violations": 0,
        "boundary_violations": 0,
        "sampler_stop_failures": 0,
        "meta_errors": [],
        "forbidden_hits": [],
    }
    run_entry = summary["runs"][0]
    assert run_entry["exit_code"] == 1
    assert run_entry["sampling"]["complete"] is True
    props = run_entry["cases"][0]["properties"]
    assert props == {
        "baseline_fault_reached": "[]",
        "baseline_raised_is_deadline": "True",
        "baseline_rollback_unchanged": "True",
        "parser_admission_lock_wait": {"duration_ms": 744.5, "sqlstate": "57014"},
    }

    # Verify forbidden-token scan flags tainted jsonl receipts and fails completeness.
    tainted = tmp_path / "tainted"
    _write_synthetic_meta(tainted, run_scope="partial", selected_labels=["candidate-controls"])
    _write_synthetic_group(
        tainted,
        "candidate-controls",
        exit_code=1,
        passed=2,
        failed=1,
        sampler_stopped=[True, True, True],
        properties=raw_props,
        extra_jsonl_field={"leak": "secret"},
    )
    tainted_summary = summarize_matrix_run(tainted)
    assert tainted_summary["audit"]["forbidden_hits"] == [
        {"file": "candidate-controls.jsonl", "token": "secret"}
    ]
    assert tainted_summary["sampling_completeness"]["audit_clean"] is False
    assert tainted_summary["sampling_completeness"]["selected_scope_complete"] is False
    assert tainted_summary["sampling_completeness"]["full_matrix_complete"] is False


def _populate_full_synthetic_matrix(directory: Path, *, baseline_4ms_exit_code: int = 0) -> None:
    _write_synthetic_meta(directory, run_scope="full", selected_labels=list(SUMMARY_ORDER))
    for spec in MATRIX_GROUP_SPECS:
        label = spec["label"]
        expected = spec["expected_calls"] or 1
        if label == "baseline-4ms" and baseline_4ms_exit_code != 0:
            _write_synthetic_group(directory, label, exit_code=baseline_4ms_exit_code, passed=0, failed=expected)
        else:
            _write_synthetic_group(directory, label, exit_code=0, passed=expected)


def test_matrix_summary_full_13_group_positive_case(tmp_path):
    run_dir = tmp_path / "full-positive"
    _populate_full_synthetic_matrix(run_dir, baseline_4ms_exit_code=1)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(run_dir)]) == 0
    summary = json.loads((run_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["run_scope"] == "full"
    assert len(summary["runs"]) == 13
    assert len(summary["test_exit_summary"]["by_label"]) == 13
    assert summary["test_exit_summary"]["nonzero_labels"] == ["baseline-4ms"]
    assert summary["test_exit_summary"]["by_label"]["baseline-4ms"] == 1
    assert summary["sampling_completeness"]["full_matrix_complete"] is True
    assert summary["sampling_completeness"]["selected_scope_complete"] is True
    assert summary["sampling_completeness"]["duplicate_labels"] == []
    assert summary["sampling_completeness"]["identity_mismatch_labels"] == []
    assert summary["sampling_completeness"]["missing_labels"] == []
    assert summary["sampling_completeness"]["incomplete_labels"] == []
    # candidate-controls legitimately has 0 call operations for CONTROL_NODES[0].
    controls = next(r for r in summary["runs"] if r["label"] == "candidate-controls")
    assert controls["sampling"]["complete"] is True
    assert controls["sampling"]["call_operations"] == 2
    assert controls["sampling"]["empty_operation_nodes"] == []


def test_matrix_summary_rejects_mislabeled_and_duplicate_group(tmp_path):
    run_dir = tmp_path / "mislabeled"
    _populate_full_synthetic_matrix(run_dir)
    exit_path = run_dir / "candidate-2ms-exit.json"
    data = json.loads(exit_path.read_text(encoding="utf-8"))
    assert data["label"] == "candidate-2ms"
    data["label"] = "candidate-0ms"
    exit_path.write_text(json.dumps(data), encoding="utf-8")

    assert run_matrix_cli(["--summarize-only", "--output-dir", str(run_dir)]) == 1
    summary = json.loads((run_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False
    assert summary["sampling_completeness"]["duplicate_labels"] == ["candidate-0ms"]
    assert len(summary["runs"]) == 13
    assert len(summary["test_exit_summary"]["by_label"]) == 13
    assert "candidate-2ms" in summary["test_exit_summary"]["by_label"]
    cand_2 = next(r for r in summary["runs"] if r["declared_label"] == "candidate-2ms")
    assert cand_2["actual_label"] == "candidate-0ms"
    assert cand_2["sampling"]["complete"] is False
    assert "label_mismatch:candidate-0ms!=candidate-2ms" in cand_2["sampling"]["reasons"]
    assert "duplicate_actual_label:candidate-0ms" in cand_2["sampling"]["reasons"]
    cand_0 = next(r for r in summary["runs"] if r["declared_label"] == "candidate-0ms")
    assert cand_0["sampling"]["complete"] is False
    assert "duplicate_actual_label:candidate-0ms" in cand_0["sampling"]["reasons"]

    # Duplicate labels on CLI or in run-meta.json are rejected immediately.
    with pytest.raises(SystemExit, match="Duplicate matrix label"):
        run_matrix_cli(["--summarize-only", "--output-dir", str(run_dir), "candidate-0ms", "candidate-0ms"])
    dup_meta_dir = tmp_path / "dup-meta"
    _write_synthetic_meta(dup_meta_dir, run_scope="partial", selected_labels=["candidate-0ms", "candidate-0ms"])
    with pytest.raises(SystemExit, match="Duplicate matrix label"):
        summarize_matrix_run(dup_meta_dir)


def test_matrix_summary_rejects_missing_node_with_same_total_count(tmp_path):
    # Duplicate node (omitting 3rd node) with total count still 3 on plugin-observed and unloaded groups.
    dup_nodes = [MATRIX_NODES[0], MATRIX_NODES[1], MATRIX_NODES[1]]
    wrong_nodes = [MATRIX_NODES[0], MATRIX_NODES[1], CONTROL_NODES[0]]
    for label in ("candidate-0ms", "candidate-unloaded"):
        for case_name, node_list, expected_reason in (
            ("dup", dup_nodes, "junit_duplicate_nodes"),
            ("wrong", wrong_nodes, "junit_unexpected_nodes"),
        ):
            case_dir = tmp_path / f"{label}-{case_name}"
            _write_synthetic_meta(case_dir, run_scope="partial", selected_labels=[label])
            _write_synthetic_group(case_dir, label, exit_code=0, passed=3, nodes=node_list)
            assert run_matrix_cli(["--summarize-only", "--output-dir", str(case_dir)]) == 1
            summary = json.loads((case_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
            reasons = summary["runs"][0]["sampling"]["reasons"]
            assert expected_reason in reasons
            assert "junit_missing_expected_nodes" in reasons
            assert summary["sampling_completeness"]["selected_scope_complete"] is False


def test_matrix_summary_rejects_excess_calls_and_records(tmp_path):
    # 4/3 excess calls.
    excess_dir = tmp_path / "excess-calls"
    _write_synthetic_meta(excess_dir, run_scope="partial", selected_labels=["candidate-0ms"])
    _write_synthetic_group(
        excess_dir,
        "candidate-0ms",
        exit_code=0,
        passed=4,
        nodes=[*MATRIX_NODES, CONTROL_NODES[0]],
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(excess_dir)]) == 1
    excess_summary = json.loads((excess_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert "excess_calls:4/3" in excess_summary["runs"][0]["sampling"]["reasons"]

    # Duplicate session record.
    dup_sess_dir = tmp_path / "dup-session"
    _write_synthetic_meta(dup_sess_dir, run_scope="partial", selected_labels=["candidate-0ms"])
    _write_synthetic_group(dup_sess_dir, "candidate-0ms", exit_code=0, passed=3, extra_session=True)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(dup_sess_dir)]) == 1
    dup_sess_summary = json.loads((dup_sess_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert "duplicate_session_record" in dup_sess_summary["runs"][0]["sampling"]["reasons"]

    # Trailing record after session.
    trail_dir = tmp_path / "trailing"
    _write_synthetic_meta(trail_dir, run_scope="partial", selected_labels=["candidate-0ms"])
    _write_synthetic_group(trail_dir, "candidate-0ms", exit_code=0, passed=3, trailing_after_session=True)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(trail_dir)]) == 1
    trail_summary = json.loads((trail_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert "session_not_last_record" in trail_summary["runs"][0]["sampling"]["reasons"]

    # Unexpected plugin receipt on candidate-unloaded.
    unexp_dir = tmp_path / "unexpected-receipt"
    _write_synthetic_meta(unexp_dir, run_scope="partial", selected_labels=["candidate-unloaded"])
    _write_synthetic_group(unexp_dir, "candidate-unloaded", exit_code=0, passed=3, write_receipt=True)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(unexp_dir)]) == 1
    unexp_summary = json.loads((unexp_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert "unexpected_probe_receipt" in unexp_summary["runs"][0]["sampling"]["reasons"]


def test_matrix_summary_rejects_wrong_version_delay_and_probe_settings(tmp_path):
    checks = [
        ("wrong-source", "baseline-0ms", {"source": CANDIDATE_SHA}, "source_mismatch"),
        ("wrong-probe-sha", "candidate-0ms", {"probe_sha256": "f" * 64}, "probe_sha_mismatch"),
        ("wrong-delay-exit", "candidate-2ms", {"delay_ms": 0}, "delay_mismatch"),
        ("wrong-delay-jsonl", "candidate-2ms", {"receipt_delay_ms": 4}, "receipt_delay_mismatch"),
        ("wrong-sampler-exit", "candidate-sampler-off", {"sampler": "live"}, "sampler_mismatch"),
        ("wrong-sampler-jsonl", "candidate-sampler-off", {"receipt_sampler": "live"}, "receipt_sampler_mismatch"),
        ("wrong-sampler-mode", "candidate-0ms", {"sampler_mode": "off"}, "receipt_sampler_mode_mismatch"),
        ("sampler-off-active", "candidate-sampler-off", {"sampler_attempts": 2}, "sampler_off_activity"),
        ("wrong-tooling-head", "tooling", {"source": "cafebabe", "head": "cafebabe"}, "source_mismatch"),
    ]
    for name, label, overrides, expected_reason in checks:
        d = tmp_path / name
        _write_synthetic_meta(d, run_scope="partial", selected_labels=[label])
        expected = MATRIX_GROUP_BY_LABEL[label]["expected_calls"] or 1
        _write_synthetic_group(d, label, exit_code=0, passed=expected, **overrides)
        assert run_matrix_cli(["--summarize-only", "--output-dir", str(d)]) == 1, name
        summary = json.loads((d / "deidentified-summary.json").read_text(encoding="utf-8"))
        assert expected_reason in summary["runs"][0]["sampling"]["reasons"], (name, summary["runs"][0]["sampling"])


def test_matrix_summary_enforces_operation_attribution_by_group_contract(tmp_path):
    # candidate-controls allows CONTROL_NODES[0] to have 0 call operations.
    ok_dir = tmp_path / "controls-ok"
    _write_synthetic_meta(ok_dir, run_scope="partial", selected_labels=["candidate-controls"])
    _write_synthetic_group(ok_dir, "candidate-controls", exit_code=0, passed=3)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(ok_dir)]) == 0

    # Rejects _LOCK_WAIT_NODE having empty call operations.
    empty_lock_dir = tmp_path / "controls-empty-lock"
    _write_synthetic_meta(empty_lock_dir, run_scope="partial", selected_labels=["candidate-controls"])
    _write_synthetic_group(
        empty_lock_dir,
        "candidate-controls",
        exit_code=0,
        passed=3,
        operations_by_node={_LOCK_WAIT_NODE: []},
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(empty_lock_dir)]) == 1
    empty_summary = json.loads((empty_lock_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert any(
        r.startswith("empty_call_operations:") for r in empty_summary["runs"][0]["sampling"]["reasons"]
    )

    # Rejects _LOCK_WAIT_NODE having only setup-phase operation.
    setup_only_dir = tmp_path / "controls-setup-only"
    _write_synthetic_meta(setup_only_dir, run_scope="partial", selected_labels=["candidate-controls"])
    _write_synthetic_group(
        setup_only_dir,
        "candidate-controls",
        exit_code=0,
        passed=3,
        operations_by_node={_LOCK_WAIT_NODE: [_make_synthetic_operation(1, "parser_admit", phase="setup")]},
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(setup_only_dir)]) == 1
    setup_summary = json.loads((setup_only_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert any(
        r.startswith("empty_call_operations:") for r in setup_summary["runs"][0]["sampling"]["reasons"]
    )

    # Rejects baseline-2ms when key_after_enqueue records http instead of parser_admit.
    wrong_kind_dir = tmp_path / "wrong-op-kind"
    _write_synthetic_meta(wrong_kind_dir, run_scope="partial", selected_labels=["baseline-2ms"])
    _write_synthetic_group(
        wrong_kind_dir,
        "baseline-2ms",
        exit_code=0,
        passed=3,
        operations_by_node={MATRIX_NODES[0]: [_make_synthetic_operation(1, "http", phase="call")]},
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(wrong_kind_dir)]) == 1
    wk_summary = json.loads((wrong_kind_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert any(
        r.startswith("missing_expected_operation_kind:") for r in wk_summary["runs"][0]["sampling"]["reasons"]
    )


def test_matrix_summary_rejects_missing_receipt_and_contract_mismatches(tmp_path):
    cases = [
        ("missing-receipt", {"write_receipt": False, "exit_code": 0, "passed": 3}, "missing_probe_receipt"),
        ("missing-session", {"write_session": False, "exit_code": 0, "passed": 3}, "missing_session_record"),
        (
            "phase-counts-mismatch",
            {"exit_code": 0, "passed": 3, "session_phase_counts": {"call:passed": 2}},
            "phase_counts_mismatch",
        ),
        (
            "session-exit-mismatch",
            {"exit_code": 0, "passed": 3, "session_exitstatus": 1},
            "session_exit_mismatch",
        ),
        (
            "exit-zero-with-failure",
            {"exit_code": 0, "passed": 2, "failed": 1},
            "exit_code_junit_mismatch",
        ),
        ("abnormal-exit-code", {"exit_code": 2, "passed": 3}, "abnormal_exit_code:2"),
        (
            "teardown-error",
            {"exit_code": 1, "passed": 2, "setup_error": 1, "teardown_error": 1},
            "teardown_errors:1",
        ),
    ]
    for name, kwargs, expected_reason in cases:
        d = tmp_path / name
        _write_synthetic_meta(d, run_scope="partial", selected_labels=["candidate-0ms"])
        _write_synthetic_group(d, "candidate-0ms", **kwargs)
        assert run_matrix_cli(["--summarize-only", "--output-dir", str(d)]) == 1, name
        summary = json.loads((d / "deidentified-summary.json").read_text(encoding="utf-8"))
        assert expected_reason in summary["runs"][0]["sampling"]["reasons"], (name, summary["runs"][0]["sampling"])

    # JUnit vs phase per-node outcome mismatch (same aggregate counts).
    swap_dir = tmp_path / "junit-phase-swap"
    _write_synthetic_meta(swap_dir, run_scope="partial", selected_labels=["candidate-0ms"])
    swapped_cases = [
        {
            "classname": _expected_junit_classname(MATRIX_NODES[0]),
            "name": MATRIX_NODES[0].split("::", 1)[-1],
            "outcome": "failure",
            "properties": {},
        },
        {
            "classname": _expected_junit_classname(MATRIX_NODES[1]),
            "name": MATRIX_NODES[1].split("::", 1)[-1],
            "outcome": "passed",
            "properties": {},
        },
        {
            "classname": _expected_junit_classname(MATRIX_NODES[2]),
            "name": MATRIX_NODES[2].split("::", 1)[-1],
            "outcome": "passed",
            "properties": {},
        },
    ]
    _write_synthetic_group(
        swap_dir,
        "candidate-0ms",
        exit_code=1,
        passed=2,
        failed=1,
        cases_override=swapped_cases,
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(swap_dir)]) == 1
    swap_summary = json.loads((swap_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert "junit_phase_outcome_mismatch" in swap_summary["runs"][0]["sampling"]["reasons"]


def test_matrix_summary_detects_missing_group_in_full_run(tmp_path):
    run_dir = tmp_path / "missing-one"
    _write_synthetic_meta(run_dir, run_scope="full", selected_labels=list(SUMMARY_ORDER))
    for spec in MATRIX_GROUP_SPECS:
        label = spec["label"]
        if label == "root-regressions":
            continue
        expected = spec["expected_calls"] or 1
        _write_synthetic_group(run_dir, label, exit_code=0, passed=expected)
    summary = summarize_matrix_run(run_dir)
    assert summary["run_scope"] == "full"
    assert summary["missing_labels"] == ["root-regressions"]
    assert summary["sampling_completeness"]["missing_labels"] == ["root-regressions"]
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False

    cli_dir = tmp_path / "missing-one-cli"
    _write_synthetic_meta(cli_dir, run_scope="full", selected_labels=list(SUMMARY_ORDER))
    for spec in MATRIX_GROUP_SPECS:
        label = spec["label"]
        if label == "root-regressions":
            continue
        expected = spec["expected_calls"] or 1
        _write_synthetic_group(cli_dir, label, exit_code=0, passed=expected)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(cli_dir)]) == 1


def test_matrix_cli_rejects_unknown_label_before_creating_output(tmp_path):
    new_dir = tmp_path / "should-not-exist"
    with pytest.raises(SystemExit, match="Unknown matrix label"):
        run_matrix_cli([
            "--output-dir",
            str(new_dir),
            "--dsn",
            "postgresql://postgres@127.0.0.1:5432/postgres",
            "--archive-root",
            str(tmp_path / "archives"),
            "unknown-label",
        ])
    assert not new_dir.exists()

    existing_dir = tmp_path / "existing-summary-dir"
    _write_synthetic_meta(existing_dir, run_scope="partial", selected_labels=["baseline-0ms"])
    with pytest.raises(SystemExit, match="Unknown matrix label"):
        run_matrix_cli(["--summarize-only", "--output-dir", str(existing_dir), "unknown-label"])
    assert not (existing_dir / "deidentified-summary.json").exists()


def test_matrix_summary_flags_all_setup_errors(tmp_path):
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["baseline-0ms"])
    _write_synthetic_group(
        tmp_path,
        "baseline-0ms",
        exit_code=1,
        passed=0,
        failed=0,
        setup_error=3,
        sampler_stopped=[True, True, True],
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(tmp_path)]) == 1
    summary = json.loads((tmp_path / "deidentified-summary.json").read_text(encoding="utf-8"))
    rec = summary["runs"][0]
    assert rec["sampling"]["complete"] is False
    assert "all_setup_errors" in rec["sampling"]["reasons"]
    assert summary["sampling_completeness"]["all_setup_error_labels"] == ["baseline-0ms"]
    assert summary["sampling_completeness"]["selected_scope_complete"] is False
    assert summary["sampling_completeness"]["full_matrix_complete"] is False


def test_matrix_summary_flags_partial_calls(tmp_path):
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["candidate-2ms"])
    _write_synthetic_group(
        tmp_path,
        "candidate-2ms",
        exit_code=1,
        passed=0,
        failed=2,
        setup_error=1,
        sampler_stopped=[True, True, True],
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(tmp_path)]) == 1
    summary = json.loads((tmp_path / "deidentified-summary.json").read_text(encoding="utf-8"))
    rec = summary["runs"][0]
    assert rec["sampling"]["complete"] is False
    assert "partial_calls:2/3" in rec["sampling"]["reasons"]
    assert summary["sampling_completeness"]["partial_call_labels"] == ["candidate-2ms"]
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


def test_matrix_summary_separates_expected_deadline_failure_from_sampling_completeness(tmp_path):
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["baseline-4ms"])
    _write_synthetic_group(
        tmp_path,
        "baseline-4ms",
        exit_code=1,
        passed=0,
        failed=3,
        setup_error=0,
        sampler_stopped=[True, True, True],
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(tmp_path)]) == 0
    summary = json.loads((tmp_path / "deidentified-summary.json").read_text(encoding="utf-8"))
    rec = summary["runs"][0]
    assert rec["test_exit"]["exit_code"] == 1
    assert rec["test_exit"]["status"] == "nonzero"
    assert summary["test_exit_summary"]["all_zero"] is False
    assert summary["test_exit_summary"]["nonzero_labels"] == ["baseline-4ms"]
    assert rec["sampling"]["complete"] is True
    assert summary["run_scope"] == "partial"
    assert summary["sampling_completeness"]["selected_scope_complete"] is True
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["unselected_matrix_labels"] == [
        label for label in SUMMARY_ORDER if label != "baseline-4ms"
    ]


def test_matrix_summary_flags_forbidden_token_and_fails_cli(tmp_path):
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["baseline-4ms"])
    _write_synthetic_group(
        tmp_path,
        "baseline-4ms",
        exit_code=1,
        passed=0,
        failed=3,
        setup_error=0,
        sampler_stopped=[True, True, True],
        extra_jsonl_field={"db_leak": "oday_native_parser_abc"},
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(tmp_path)]) == 1
    summary = json.loads((tmp_path / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["audit"]["forbidden_hits"] == [
        {"file": "baseline-4ms.jsonl", "token": "oday_native_parser_"}
    ]
    assert summary["sampling_completeness"]["audit_clean"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


def test_matrix_cli_subprocess_exit_codes_and_pressure_abort_receipt(tmp_path, monkeypatch):
    script = str(ROOT / "tests/tooling/test_native_intake_parser_timing.py")
    sub_env = {**os.environ, "PYTHONPATH": str(ROOT)}
    clean_cwd = tmp_path / "clean-cwd"
    clean_cwd.mkdir()

    ok_dir = tmp_path / "cli-ok"
    _write_synthetic_meta(ok_dir, run_scope="partial", selected_labels=["candidate-unloaded"])
    _write_synthetic_group(ok_dir, "candidate-unloaded", exit_code=0, passed=3)
    res_ok = subprocess.run(
        [sys.executable, script, "--summarize-only", "--output-dir", str(ok_dir)],
        cwd=clean_cwd,
        env=sub_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    missing_dir = tmp_path / "cli-missing"
    _write_synthetic_meta(missing_dir, run_scope="full", selected_labels=list(SUMMARY_ORDER))
    _write_synthetic_group(missing_dir, "candidate-unloaded", exit_code=0, passed=3)
    res_missing = subprocess.run(
        [sys.executable, script, "--summarize-only", "--output-dir", str(missing_dir)],
        cwd=clean_cwd,
        env=sub_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_missing.returncode == 1, res_missing.stdout + res_missing.stderr

    res_unknown = subprocess.run(
        [sys.executable, script, "--summarize-only", "--output-dir", str(ok_dir), "not-a-label"],
        cwd=clean_cwd,
        env=sub_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_unknown.returncode != 0
    assert "Unknown matrix label" in (res_unknown.stdout + res_unknown.stderr)

    # Host-pressure timeout writes de-identified abort receipt, stops without retrying, returns 1.
    abort_out = tmp_path / "pressure-abort"
    executed = []

    def fake_check_output(cmd, *args, **kwargs):
        if "rev-parse" in cmd:
            return "deadbeef\n"
        return "160009\n"

    def fake_quiet(*args, **kwargs):
        raise TimeoutError("Host CPU pressure avg10 stayed >= 40%")

    def fake_run(*args, **kwargs):
        executed.append(args)
        raise AssertionError("subprocess.run must not be called after quiet gate timeout")

    current_module = sys.modules[__name__]
    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        current_module,
        "prepare_matrix_archives",
        lambda repo, archive_root: {"probe_sha256": "a" * 64, "rollback_harness_sha256": "c" * 64},
    )
    monkeypatch.setattr(current_module, "wait_for_quiet_cpu", fake_quiet)
    monkeypatch.setattr(current_module, "_probe_sha256", lambda root: "a" * 64)

    rc = run_matrix_cli([
        "--output-dir",
        str(abort_out),
        "--dsn",
        "postgresql://postgres@127.0.0.1:5432/postgres",
        "--archive-root",
        str(tmp_path / "archives"),
        "--max-cpu-psi",
        "40",
        "--wait-quiet-seconds",
        "5",
        "candidate-unloaded",
        "candidate-sampler-off",
    ])
    assert rc == 1
    assert executed == []
    abort_receipt = json.loads((abort_out / "host-pressure-abort.json").read_text(encoding="utf-8"))
    assert abort_receipt["label"] == "candidate-unloaded"
    assert abort_receipt["error_class"] == "TimeoutError"
    assert abort_receipt["max_cpu_psi"] == 40.0
    summary = json.loads((abort_out / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["missing_labels"] == ["candidate-unloaded", "candidate-sampler-off"]
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


if __name__ == "__main__":
    raise SystemExit(run_matrix_cli())
