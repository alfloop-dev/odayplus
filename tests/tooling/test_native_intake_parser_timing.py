"""Probe contract tests; PG controls use only their own throwaway database.

Product comparison nodes remain the existing admission/HTTP tests, not these
controls. Run live controls with INTAKE_TEST_DATABASE_URL on isolated PG16.

This file is also the serial matrix runner. From a clean commit, with both
directories absent and INTAKE_TEST_DATABASE_URL naming a disposable PG16::

    PYTHONPATH="$PWD" uv run python -m tests.tooling.test_native_intake_parser_timing \\
      --output-dir OUT --archive-root SOURCES --max-cpu-psi 40 [LABEL...]

It extracts the submission, baseline and candidate commits, runs each group from
its own verified source and writes only allow-listed fields. Test exits,
measurement completeness and control results are reported separately; exit 0
needs complete measurements, established controls and a clean audit, NOT passing
product tests. The tool's own group is the exception: it must pass as the whole
collected file, with the 6ms PostgreSQL control. Raw pytest/JUnit output is never
written.

Each group gets a one-time run ID. The probe writes it, and the PostgreSQL version
its observed connections reported, into the group's JSONL; the exit receipt then
records the same ID, that file's SHA256 and that version beside the exit code.
Baseline and candidate compare only when both groups prove this. The preflight
version only decides whether to start.

The summary first decides, once per group, whether its receipts may be read:
bound (provably one execution), single_only (an older receipt without these fields,
or a group without the probe: readable alone, never paired) or untrusted (the files
contradict each other, or there is no valid exit code or timing file). An untrusted
group keeps its exit receipt's own result and the reasons; everything a timing file
would show is "unknown". Only a single final session record matching the exit code
shows that the timing file is the whole of that execution.

SQLSTATE 57014/55P03, a 409 or a conflict is reported as observed and never proves
by itself that the 750ms root expired: see _expiry for what does.
"""
from __future__ import annotations

import argparse
import ast
import contextvars
import functools
import hashlib
import inspect
import itertools
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.native_intake_parser_timing import (
    TimingProbe,
    connection_source,
    error_category,
    sql_deadline_past_root,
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


def test_sampler_bypasses_outer_cursor_execute_wrapper_and_preserves_sequence(monkeypatch):
    import psycopg

    sampler_sql_calls = []
    product_sql_calls = []
    probe = None

    sampler_conn = SimpleNamespace(
        info=make_info(host="127.0.0.1", port=5432, dbname="postgres", backend_pid=999),
        execute=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("sampler must bypass connection.execute")),
    )

    class SamplerCursor:
        connection = sampler_conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def fetchall(self):
            return [(101, "app_db", "active", None)]

    sampler_conn.cursor = lambda: SamplerCursor()
    product_conn = make_connection(host="127.0.0.1", port=5432, dbname="app_db", backend_pid=101)
    product_cursor = SimpleNamespace(connection=product_conn)

    def driver_execute(cursor, statement, params=None, *args, **kwargs):
        if "pg_stat_activity" in statement:
            assert cursor.connection is sampler_conn
            sampler_sql_calls.append((statement, params))
            return cursor
        product_sql_calls.append(statement)
        assert probe is not None
        probe.sample(sampler_conn)
        return "product-ok"

    monkeypatch.setattr(psycopg.Cursor, "execute", driver_execute)
    probe = TimingProbe(delay_ms=0, sample_ms=10, sampler="live")
    probe.phase = "call"
    monkeypatch.setattr(probe, "start_sampler", lambda: None)
    probe.install()
    observations = []
    try:
        wrapped_execute = psycopg.Cursor.execute

        def observe(cursor, statement, *args, **kwargs):
            start = time.monotonic()
            try:
                return wrapped_execute(cursor, statement, *args, **kwargs)
            finally:
                observations.append((str(statement), (time.monotonic() - start) * 1000))

        with monkeypatch.context() as patch:
            patch.setattr(psycopg.Cursor, "execute", observe)
            with probe.observe("parser_admit"):
                assert psycopg.Cursor.execute(product_cursor, "WITH observed AS MATERIALIZED SELECT 1") == "product-ok"
                assert psycopg.Cursor.execute(product_cursor, "WITH observed AS MATERIALIZED SELECT 2") == "product-ok"
    finally:
        probe.close()

    receipt = probe.receipt()
    op = receipt["operations"][0]
    assert len(sampler_sql_calls) == 2
    assert len(product_sql_calls) == 2
    assert receipt["sampler"]["attempts"] == 2
    assert receipt["sampler"]["errors"] == []
    assert receipt["sampler"]["stopped"] is True
    assert [q["wait"]["status"] for q in op["queries"]] == ["sampled_no_lock", "sampled_no_lock"]
    assert all(q["wait"]["known_samples"] == 1 for q in op["queries"])
    assert len(observations) == 2 == op["sql_count"] == op["deadline_sql_count"]
    assert not any("pg_stat_activity" in stmt for stmt, _ in observations)
    budget_sql = ["WITH observed AS MATERIALIZED" in stmt for stmt, _ in observations]
    assert budget_sql == [True, True]
    assert any(left and right for left, right in zip(budget_sql, budget_sql[1:], strict=False))
    assert len(receipt["connections"]) == 1
    assert probe.unobserved_intervals == []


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


_ACTIVE_GATE_SQL = """/* WITH observed AS MATERIALIZED */
WITH RECURSIVE hold_active(step) AS (
    SELECT 0
    UNION ALL
    SELECT step + 1
    FROM hold_active
    WHERE CASE
        WHEN step >= 2500 THEN FALSE
        WHEN pg_try_advisory_lock_shared(%s) THEN FALSE
        ELSE pg_sleep(0.002) IS NOT NULL
    END
)
SELECT pg_advisory_unlock_shared(%s) FROM (SELECT max(step) FROM hold_active) s
"""

_LOCK_GATE_55P03_SQL = """DO $$
BEGIN
    PERFORM 1 FROM probe WHERE id = 2 FOR UPDATE;
    PERFORM 1 FROM probe WHERE id = 1 FOR UPDATE NOWAIT;
    UPDATE probe SET value = 1 WHERE id = 1;
END $$;"""


def _deidentified_error_info(stage: str, exc: BaseException, *, exit_code: int | None = None) -> dict:
    if isinstance(exc, RuntimeError) and hasattr(exc, "_control_error_info"):
        return dict(exc._control_error_info)
    info = {"stage": stage, **error_category(exc)}
    if exit_code is not None:
        info["exit_code"] = exit_code
    return info


def _raise_deidentified_control_error(
    stage: str,
    exc: BaseException,
    *,
    exit_code: int | None = None,
    error_type: type[Exception] = RuntimeError,
) -> None:
    info = _deidentified_error_info(stage, exc, exit_code=exit_code)
    err = error_type(json.dumps(info, sort_keys=True))
    err._control_error_info = info
    err._control_cleanup_errors = list(getattr(exc, "_control_cleanup_errors", []))
    for error in err._control_cleanup_errors:
        err.add_note(json.dumps(error, sort_keys=True))
    err.__cause__ = None
    err.__context__ = None
    err.__suppress_context__ = True
    raise err


def _call_deidentified(stage: str, fn, *args, **kwargs):
    err_info = None
    cleanup_errors = []
    try:
        return fn(*args, **kwargs)
    except AssertionError:
        raise
    except Exception as exc:
        err_info = _deidentified_error_info(stage, exc)
        cleanup_errors = getattr(exc, "_control_cleanup_errors", [])
    err = RuntimeError(json.dumps(err_info, sort_keys=True))
    err._control_error_info = err_info
    err._control_cleanup_errors = cleanup_errors
    for error in cleanup_errors:
        err.add_note(json.dumps(error, sort_keys=True))
    raise err from None


def _cleanup_deidentified(stage, fn, *args, **kwargs):
    """Keep the primary failure while reporting, never swallowing, a cleanup failure."""
    primary = sys.exception()
    failure = None
    try:
        fn(*args, **kwargs)
    except AssertionError as exc:
        if primary is None:
            raise  # A background control assertion remains the primary assertion.
        failure = _deidentified_error_info(stage, exc)
        forwarded = list(getattr(exc, "_control_cleanup_errors", []))
    except BaseException as exc:
        failure = _deidentified_error_info(stage, exc)
        forwarded = list(getattr(exc, "_control_cleanup_errors", []))
    if failure is not None:
        failures = [failure, *forwarded]
        if primary is not None:
            errors = getattr(primary, "_control_cleanup_errors", [])
            primary._control_cleanup_errors = [*errors, *failures]
            for error in failures:
                primary.add_note(json.dumps(error, sort_keys=True))
        else:
            err = RuntimeError(json.dumps(failure, sort_keys=True))
            err._control_error_info = failure
            err._control_cleanup_errors = forwarded
            for error in forwarded:
                err.add_note(json.dumps(error, sort_keys=True))
            raise err


class _ControlDatabase:
    """This file's direct driver boundary; yielded connections keep their identity."""

    def __init__(self, database):
        self.database = database

    def url(self):
        return self.database.url()

    @contextmanager
    def connect(self, **kwargs):
        connection = _call_deidentified("connect", self.database.connect, **kwargs)
        try:
            _call_deidentified("context_enter", connection.__enter__)
            failure = None
            cleanup_errors = []
            try:
                yield connection
            except AssertionError:
                raise  # Keep the original control assertions, not driver diagnostics.
            except Exception as exc:
                failure = _deidentified_error_info("execute_or_fetch", exc)
                cleanup_errors = getattr(exc, "_control_cleanup_errors", [])
            if failure is not None:
                err = RuntimeError(json.dumps(failure, sort_keys=True))
                err._control_error_info = failure
                err._control_cleanup_errors = cleanup_errors
                for error in cleanup_errors:
                    err.add_note(json.dumps(error, sort_keys=True))
                raise err from None
            _call_deidentified("commit", connection.commit)
        finally:
            try:
                # psycopg.__exit__ logs and swallows rollback failures with raw
                # driver diagnostics. Own both boundaries instead, including
                # rollback after a failed commit or context-enter check.
                if sys.exception() is not None:
                    _cleanup_deidentified("rollback_cleanup", connection.rollback)
            finally:
                _cleanup_deidentified("close", connection.close)


def _summarize_nested_control_failure(
    returncode: int,
    records: list[dict],
    junit_cases: list[dict] | None,
) -> dict:
    phase_outcomes = {}
    operation_errors = []
    sampler_errors = []
    for row in records:
        kind = row.get("type")
        if kind == "phase":
            key = f"{row.get('phase')}:{row.get('outcome')}"
            phase_outcomes[key] = phase_outcomes.get(key, 0) + 1
        elif kind == "test":
            for op in row.get("operations") or ():
                if op.get("error"):
                    operation_errors.append(op["error"])
            for err in (row.get("sampler") or {}).get("errors") or ():
                if err not in sampler_errors:
                    sampler_errors.append(err)
    error_classes = []
    error_phases = []
    for case in junit_cases or ():
        err_cls = case.get("error_class")
        if err_cls and err_cls not in error_classes:
            error_classes.append(err_cls)
        err_phase = case.get("error_phase")
        if err_phase and err_phase not in error_phases:
            error_phases.append(err_phase)
    for err in operation_errors:
        err_cls = err.get("class")
        if err_cls and err_cls not in error_classes:
            error_classes.append(err_cls)
    if phase_outcomes.get("setup:failed") or "setup" in error_phases:
        stage = "setup"
    elif phase_outcomes.get("call:failed") or any(
        case.get("outcome") == "failure" for case in junit_cases or ()
    ):
        stage = "call"
    elif phase_outcomes.get("teardown:failed") or "teardown" in error_phases:
        stage = "teardown"
    else:
        stage = "subprocess"
    return {
        "stage": stage,
        "exit_code": returncode,
        "error_class": error_classes[0] if error_classes else None,
        "error_classes": error_classes,
        "phase_outcomes": phase_outcomes,
        "operation_errors": operation_errors,
        "sampler_errors": sampler_errors,
    }


def _driver_exec(driver_execute, connection, statement, params=None, *, fetch=False):
    with connection.cursor() as cursor:
        driver_execute(cursor, statement, params)
        return cursor.fetchone() if fetch else None


def _advisory_lock_key_parts(key):
    return (key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF


@contextmanager
def _controller_advisory_locks(driver_execute, controller, lock_keys, *, timeout=5.0):
    acquired = []
    acquired_lock = threading.Lock()
    deadline = time.monotonic() + timeout

    def _unlock_one(key):
        _driver_exec(driver_execute, controller, "SELECT pg_advisory_unlock(%s)", (key,), fetch=True)
        row = _driver_exec(
            driver_execute, controller,
            "SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() "
            "AND locktype='advisory' AND classid=%s AND objid=%s AND objsubid=1",
            _advisory_lock_key_parts(key), fetch=True,
        )
        assert row == (0,), "Controller advisory lock was not released"

    def release(key):
        with acquired_lock:
            if key not in acquired:
                return
            # Keep the key until a separate server read confirms release,
            # including failure before sending unlock or before fetching it.
            _call_deidentified("advisory_lock_release", _unlock_one, key)
            acquired.remove(key)

    def _release_all(keys):
        errors = []
        for held in reversed(keys):
            try:
                release(held)
            except BaseException as exc:
                errors.append(_deidentified_error_info("advisory_lock_cleanup", exc))
        if acquired:
            # Close this dedicated controller if its server outcome is still
            # uncertain; its session locks cannot outlive the control region.
            try:
                controller.close()
                assert controller.closed, "Controller connection did not close"
                acquired.clear()
            except BaseException as exc:
                errors.append(_deidentified_error_info("close", exc))
        return errors

    try:
        for index, key in enumerate(lock_keys, start=1):
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Advisory lock acquisition timed out at lock {index}/{len(lock_keys)} "
                        f"after {timeout}s (released {len(acquired)} prior lock(s))"
                    )
                # The server can acquire a lock without the client receiving
                # its row. Register that uncertainty before execute/fetch.
                with acquired_lock:
                    acquired.append(key)
                row = _call_deidentified(
                    "advisory_lock_acquire",
                    _driver_exec,
                    driver_execute,
                    controller,
                    "SELECT pg_try_advisory_lock(%s)",
                    (key,),
                    fetch=True,
                )
                if row == (True,):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Advisory lock acquisition timed out after late lock "
                            f"{index}/{len(lock_keys)} after {timeout}s "
                            f"(released {len(acquired)} lock(s))"
                        )
                    break
                assert row == (False,), "Unknown controller try-lock result"
                with acquired_lock:
                    acquired.remove(key)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Advisory lock acquisition timed out at lock {index}/{len(lock_keys)} "
                        f"after {timeout}s (released {len(acquired)} prior lock(s))"
                    )
                time.sleep(min(0.005, remaining))
    except BaseException:
        with acquired_lock:
            to_release = list(acquired)
        cleanup_errors = _release_all(to_release)
        for error in cleanup_errors:
            primary = sys.exception()
            primary._control_cleanup_errors = [*getattr(primary, "_control_cleanup_errors", []), error]
            primary.add_note(json.dumps(error, sort_keys=True))
        raise

    try:
        yield release
    finally:
        with acquired_lock:
            to_release = list(acquired)
        cleanup_errors = _release_all(to_release)
        if cleanup_errors:
            primary = sys.exception()
            if primary is not None:
                for error in cleanup_errors:
                    primary._control_cleanup_errors = [*getattr(primary, "_control_cleanup_errors", []), error]
                    primary.add_note(json.dumps(error, sort_keys=True))
            else:
                err = RuntimeError(json.dumps(cleanup_errors[0], sort_keys=True))
                err._control_error_info = cleanup_errors[0]
                err._control_cleanup_errors = cleanup_errors[1:]
                for error in cleanup_errors[1:]:
                    err.add_note(json.dumps(error, sort_keys=True))
                raise err


def _wait_for_backend_state(
    driver_execute,
    controller,
    pid,
    *,
    expected_state,
    expected_wait_type=None,
    disallow_wait_type=None,
    timeout=5.0,
    abort_event=None,
):
    deadline = time.monotonic() + timeout
    row = None
    while time.monotonic() < deadline:
        if abort_event is not None and abort_event.is_set():
            raise AssertionError(
                f"Aborted while waiting for state={expected_state!r} "
                f"(expected_wait_type={expected_wait_type!r}, "
                f"disallow_wait_type={disallow_wait_type!r}); last={row!r}"
            )
        row = _call_deidentified(
            "wait_backend_state",
            _driver_exec,
            driver_execute,
            controller,
            "SELECT state, wait_event_type FROM pg_stat_activity WHERE pid=%s",
            (pid,),
            fetch=True,
        )
        if row is not None and row[0] == expected_state and (
            expected_wait_type is None or row[1] == expected_wait_type
        ) and (
            disallow_wait_type is None or row[1] != disallow_wait_type
        ):
            return row
        time.sleep(0.005)
    raise AssertionError(
        f"Backend did not reach state={expected_state!r} "
        f"(expected_wait_type={expected_wait_type!r}, "
        f"disallow_wait_type={disallow_wait_type!r}); last={row!r}"
    )


def _wait_for_pending_query(
    probe,
    *,
    actor_pid,
    operation,
    query_id=None,
    require_lock_sample=False,
    min_execute_ms=0.0,
    timeout=5.0,
    abort_event=None,
):
    deadline = time.monotonic() + timeout
    matched_start_ms = None
    has_lock_sample = False
    while time.monotonic() < deadline:
        if abort_event is not None and abort_event.is_set():
            raise AssertionError(
                f"Aborted waiting for pending query (query_id={query_id!r}, "
                f"require_lock_sample={require_lock_sample!r}, "
                f"matched_start_ms={matched_start_ms!r}, has_lock_sample={has_lock_sample!r})"
            )
        with probe.lock:
            op_queries = operation["queries"]
            for _, p_pid, q in probe.pending.values():
                if (
                    p_pid != actor_pid
                    or q is None
                    or q["execute_start_ms"] is None
                    or (query_id is not None and q["id"] != query_id)
                    or not any(candidate is q for candidate in op_queries)
                ):
                    continue
                matched_start_ms = q["execute_start_ms"]
                has_lock_sample = any(
                    s["category"] == "Lock"
                    and q["execute_start_ms"] <= s["start_ms"] <= s["end_ms"]
                    for s in q["_samples"]
                )
                break
        if matched_start_ms is not None and (not require_lock_sample or has_lock_sample):
            if min_execute_ms <= 0.0 or (probe.now() - matched_start_ms) >= min_execute_ms:
                return matched_start_ms
        time.sleep(0.005)
    if require_lock_sample and matched_start_ms is not None and not has_lock_sample:
        raise AssertionError(
            f"Sampler did not capture a Lock sample within {timeout}s for query_id={query_id!r}"
        )
    raise AssertionError(
        f"Pending query condition not met within {timeout}s "
        f"(query_id={query_id!r}, require_lock_sample={require_lock_sample!r}, "
        f"min_execute_ms={min_execute_ms!r}, matched_start_ms={matched_start_ms!r}, "
        f"has_lock_sample={has_lock_sample!r})"
    )


def _watch_sampler_connect(
    monkeypatch,
    *,
    delay_s=0.0,
    release_before_connect=None,
    ready_event=None,
    gate_timeout=5.0,
    stop_event=None,
):
    import psycopg

    real_connect = psycopg.connect
    connect_errors = []

    def _fail(stage, exc):
        connect_errors.append(_deidentified_error_info(stage, exc))
        if ready_event is not None:
            ready_event.set()
        raise exc

    def watched_connect(*args, **kwargs):
        if kwargs.get("application_name") == "parser-timing-sampler":
            if release_before_connect is not None:
                deadline = time.monotonic() + gate_timeout
                while True:
                    if stop_event is not None and stop_event.is_set():
                        _fail(
                            "connect_gate_stop",
                            RuntimeError("Sampler stopped before connect gate opened"),
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        _fail(
                            "connect_gate_timeout",
                            TimeoutError(f"Sampler connect gate timed out after {gate_timeout}s"),
                        )
                    opened = release_before_connect.is_set()
                    wait_slice = min(0.01, remaining)
                    if not opened:
                        opened = release_before_connect.wait(timeout=wait_slice)
                    if stop_event is not None and stop_event.is_set():
                        _fail(
                            "connect_gate_stop",
                            RuntimeError("Sampler stopped before connect gate opened"),
                        )
                    if time.monotonic() >= deadline or (not opened and wait_slice >= remaining):
                        _fail(
                            "connect_gate_timeout",
                            TimeoutError(f"Sampler connect gate timed out after {gate_timeout}s"),
                        )
                    if opened:
                        break
            if delay_s > 0:
                if stop_event is not None:
                    if stop_event.wait(timeout=delay_s):
                        _fail(
                            "connect_delay_stop",
                            RuntimeError("Sampler stopped before connect delay elapsed"),
                        )
                else:
                    time.sleep(delay_s)
            try:
                return real_connect(*args, **kwargs)
            except BaseException as exc:
                _fail("connect", exc)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", watched_connect)
    return connect_errors


def _install_sample_gate(monkeypatch, probe, *, gated=True, post_ready_delay_s=0.0):
    orig_sample = probe.sample
    ready = threading.Event()
    allow = threading.Event()
    done = threading.Event()
    release = threading.Event()
    ungated = threading.Event()
    delay_state = {"applied": False}
    delay_lock = threading.Lock()

    def gated_sample(connection):
        ready.set()
        if post_ready_delay_s > 0:
            should_delay = False
            with probe.lock:
                has_obs = any(q is not None for _, _, q in probe.pending.values())
            if has_obs:
                with delay_lock:
                    if not delay_state["applied"]:
                        delay_state["applied"] = True
                        should_delay = True
            if should_delay and probe.stop.wait(timeout=post_ready_delay_s):
                return None
        if not gated or ungated.is_set():
            return orig_sample(connection)
        while not (allow.is_set() or probe.stop.is_set() or release.is_set() or ungated.is_set()):
            allow.wait(timeout=0.01)
        if probe.stop.is_set() or release.is_set():
            return None
        if ungated.is_set():
            return orig_sample(connection)
        try:
            return orig_sample(connection)
        finally:
            allow.clear()
            done.set()

    monkeypatch.setattr(probe, "sample", gated_sample)
    return SimpleNamespace(ready=ready, allow=allow, done=done, release=release, ungated=ungated)


def _run_pg16_wait_controls(
    intake_blank_db,
    monkeypatch,
    mode,
    *,
    post_ready_delay_s=0.0,
    lock_acquire_timeout=5.0,
    lock_wait_timeout=5.0,
    lock_sample_timeout=None,
    receipt_sink=None,
):
    import psycopg
    from psycopg.errors import LockNotAvailable, QueryCanceled

    from modules.listing.application.native_intake_pending_commands import NativeIntakeCommandBudget

    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    real_driver_execute = psycopg.Cursor.execute
    def _setup_wait_probe():
        with database.connect(options="-c statement_timeout=5000 -c lock_timeout=5000") as connection:
            ver = int(connection.execute("SHOW server_version_num").fetchone()[0])
            assert 160000 <= ver < 170000
            connection.execute("CREATE TABLE probe (id integer PRIMARY KEY, value integer)")
            connection.execute("INSERT INTO probe VALUES (1, 0), (2, 0)")
            return ver

    version = _call_deidentified("setup", _setup_wait_probe)
    early = mode.removesuffix("_before_the_root") if mode.endswith("_before_the_root") else None
    locked, budget, refused_at = early or mode == "lock", None, []
    use_lock_gate = mode in ("lock", "55P03_before_the_root")
    execute = psycopg.Cursor.execute

    def returns_late(cursor, *args, **kwargs):
        try:
            return execute(cursor, *args, **kwargs)
        except (LockNotAvailable, QueryCanceled):
            refused_at.append(time.monotonic())
            time.sleep(max(0, budget._monotonic_deadline + .020 - time.monotonic()))
            raise

    probe = TimingProbe(delay_ms=2, sample_ms=2,
        sampler="fail" if mode == "sampling_failure" else "live")
    probe.phase = "call"
    gate = _install_sample_gate(
        monkeypatch,
        probe,
        gated=(mode == "no_lock"),
        post_ready_delay_s=post_ready_delay_s,
    )
    connect_errors = (
        [] if mode == "sampling_failure"
        else _watch_sampler_connect(monkeypatch, ready_event=gate.ready, stop_event=probe.stop)
    )
    abort_event = threading.Event()
    caught = None

    def release_after_lock_sample(actor_pid, active_op, observer_conn, gate_conn):
        triggered = False
        sample_timeout = lock_wait_timeout if lock_sample_timeout is None else lock_sample_timeout
        try:
            _wait_for_backend_state(
                real_driver_execute,
                observer_conn,
                actor_pid,
                expected_state="active",
                expected_wait_type="Lock",
                timeout=lock_wait_timeout,
                abort_event=abort_event,
            )
            _wait_for_pending_query(
                probe,
                actor_pid=actor_pid,
                operation=active_op,
                require_lock_sample=True,
                min_execute_ms=105.0,
                timeout=sample_timeout,
                abort_event=abort_event,
            )
            if use_lock_gate:
                _call_deidentified("rollback", gate_conn.rollback)
                triggered = True
            else:
                cancelled_row = _call_deidentified(
                    "cancel",
                    _driver_exec,
                    real_driver_execute,
                    observer_conn,
                    "SELECT pg_cancel_backend(%s)",
                    (actor_pid,),
                    fetch=True,
                )
                assert cancelled_row == (True,)
                triggered = True
        finally:
            if use_lock_gate:
                _cleanup_deidentified("rollback_cleanup", gate_conn.rollback)
            elif not triggered:
                _cleanup_deidentified(
                    "cancel_cleanup", _driver_exec, real_driver_execute, observer_conn,
                    "SELECT pg_cancel_backend(%s)", (actor_pid,),
                )

    def hold_first_query(controller, actor_pid, active_op, lock_key, release_lock):
        try:
            q_start_ms = _wait_for_pending_query(
                probe,
                actor_pid=actor_pid,
                operation=active_op,
                query_id=1,
                timeout=5.0,
                abort_event=abort_event,
            )
            if mode == "no_lock":
                _wait_for_backend_state(
                    real_driver_execute,
                    controller,
                    actor_pid,
                    expected_state="active",
                    disallow_wait_type="Lock",
                    timeout=5.0,
                    abort_event=abort_event,
                )
                gate.done.clear()
                gate.allow.set()
                assert gate.done.wait(timeout=5.0), "Background sampler did not sample active query"
            else:
                until = time.monotonic() + 5.0
                has_error = False
                while time.monotonic() < until and not abort_event.is_set():
                    with probe.lock:
                        has_error = bool(probe.monitor["errors"])
                    if has_error:
                        break
                    time.sleep(.005)
                assert has_error, "Sampling failure did not record a sampler error"
            remaining_ms = 65.0 - (probe.now() - q_start_ms)
            if remaining_ms > 0:
                time.sleep(remaining_ms / 1000)
        finally:
            release_lock(lock_key)

    if early:
        monkeypatch.setattr(psycopg.Cursor, "execute", returns_late)
    probe.install()
    if receipt_sink is not None:
        receipt_sink["probe"] = probe
    try:
        if mode != "sampling_failure":
            assert gate.ready.wait(timeout=5.0), "Background sampler did not become ready"
            assert not connect_errors, (
                f"Background sampler connect failed: {json.dumps(connect_errors, sort_keys=True)}"
            )
        conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
        with (
            database.connect(autocommit=False, options=conn_opts) as blocker,
            database.connect(autocommit=False, options=conn_opts) as actor,
        ):
            def _setup_actor_and_blocker():
                actor.execute("SET LOCAL statement_timeout='5s'")
                actor.execute("SET LOCAL lock_timeout='5s'")
                if locked:
                    blocker.execute("SELECT * FROM probe WHERE id=1 FOR UPDATE")

            _call_deidentified("setup", _setup_actor_and_blocker)
            with probe.observe("parser_admit") as active_op, ThreadPoolExecutor(1) as pool:
                if locked:
                    actor_pid = actor.info.backend_pid
                    with (
                        database.connect(autocommit=True, options=conn_opts) as observer_conn,
                        database.connect(
                            autocommit=(not use_lock_gate),
                            options=conn_opts,
                        ) as gate_conn,
                    ):
                        if use_lock_gate:
                            _call_deidentified(
                                "setup",
                                _driver_exec,
                                real_driver_execute,
                                gate_conn,
                                "SELECT 1 FROM probe WHERE id=2 FOR UPDATE NOWAIT",
                                fetch=True,
                            )
                        budget = NativeIntakeCommandBudget(
                            SimpleNamespace(engine=None, _clock=lambda: datetime.now(UTC))
                        )
                        trigger = pool.submit(
                            release_after_lock_sample,
                            actor_pid,
                            active_op,
                            observer_conn,
                            gate_conn,
                        )
                        try:
                            sql = _LOCK_GATE_55P03_SQL if use_lock_gate else "UPDATE probe SET value=1 WHERE id=1"
                            with pytest.raises((LockNotAvailable, QueryCanceled)) as caught:
                                actor.execute(sql)
                            expected_states = (
                                {early} if early else {"55P03"}
                            )
                            assert caught.value.sqlstate in expected_states
                        finally:
                            abort_event.set()
                            _cleanup_deidentified("controller_result", trigger.result, timeout=10)
                    _call_deidentified("rollback", actor.rollback)
                else:
                    actor_pid = actor.info.backend_pid
                    lock_key = (actor_pid << 8) | 1
                    with database.connect(autocommit=True, options=conn_opts) as controller:
                        with _controller_advisory_locks(
                            real_driver_execute,
                            controller,
                            (lock_key,),
                            timeout=lock_acquire_timeout,
                        ) as release_lock:
                            holder = pool.submit(
                                hold_first_query,
                                controller,
                                actor_pid,
                                active_op,
                                lock_key,
                                release_lock,
                            )
                            try:
                                assert actor.execute(_ACTIVE_GATE_SQL, (lock_key, lock_key)).fetchone() == (True,)
                            finally:
                                abort_event.set()
                                gate.release.set()
                                gate.allow.set()
                                _cleanup_deidentified("controller_result", holder.result, timeout=10)
                    abort_event.clear()
                    gate.release.clear()
                    gate.ungated.set()
                    gate.allow.set()
                    for _ in range(3):
                        actor.execute("SELECT pg_sleep(.080)")
            def _verify_probe():
                with database.connect(options=conn_opts) as verifier:
                    return verifier.execute("SELECT id, value FROM probe ORDER BY id").fetchall()

            rows = _call_deidentified("verify", _verify_probe)
            assert rows == [(1, 0), (2, 0)]
    finally:
        abort_event.set()
        probe.stop.set()
        gate.release.set()
        gate.allow.set()
        probe.close()
        if receipt_sink is not None:
            receipt_sink["receipt"] = probe.receipt()
    receipt = receipt_sink["receipt"] if receipt_sink is not None else probe.receipt()
    assert receipt["sampler"]["stopped"]
    assert receipt["connections"] == [{"connection": 1, "server_version_num": version}]
    operation = receipt["operations"][0]
    assert None not in _read_waits(receipt).values()  # the contract the summary applies
    observed = operation["queries"][0]
    if mode == "no_lock":
        waits = [q["wait"] for q in operation["queries"]]
        assert len(waits) == 4 and not any(wait["categories"].get("Lock") for wait in waits)
        # An unknown one stays unknown: it is left out, not counted as a SQL without a lock.
        observed = next((q for q in operation["queries"] if q["wait"]["status"] == "sampled_no_lock"), observed)
    if early:
        # The cancellation came first, but all which the receipt has of it reads like the root's own expiry.
        assert refused_at[0] < budget._monotonic_deadline
        assert observed["execute_end_ms"] > operation["budgets"][0]["monotonic_deadline_ms"]
        assert operation["budgets"][0]["sql_deadline_shortened_ms"] == 0
    if locked:
        operation["error"] = observed["error"]  # as if the operation had let it through
        assert _expiry(operation) == {"cause": UNKNOWN, "evidence": None, "sqlstate": caught.value.sqlstate}
    if mode == "sampling_failure":
        assert observed["wait"]["status"] == "unknown"
        assert receipt["sampler"]["errors"]
    else:
        assert observed["wait"]["status"] == ("sampled_lock" if locked else "sampled_no_lock")
        assert not receipt["sampler"]["errors"]
    assert observed["execute_ms"] >= (100 if locked else 60)
    assert observed["injected_ms"] >= 2
    assert observed["execute_start_ms"] >= observed["injection_end_ms"]


@pytest.mark.requires_live_env
@pytest.mark.parametrize("mode", ["no_lock", "lock", "sampling_failure", "57014_before_the_root", "55P03_before_the_root"])
def test_pg16_wait_controls(intake_blank_db, monkeypatch, mode):
    """Two controls end a real lock wait before the 750ms root, but Cursor.execute returns after it.

    A sample taken once the server is done, but before Cursor.execute returns, finds the backend idle. It is
    unknown, and so is that SQL's wait. no_lock therefore runs several SQLs and synchronizes the first active
    window with the real background sampler so at least one query captures known non-lock samples only.
    """
    _run_pg16_wait_controls(intake_blank_db, monkeypatch, mode)


@pytest.mark.requires_live_env
def test_pg16_idle_in_transaction_and_overlap_remain_unknown(intake_blank_db, monkeypatch):
    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    probe.install()
    try:
        with database.connect(autocommit=False) as actor, database.connect(autocommit=True) as sampler:
            assert connection_source(actor) is not None
            assert connection_source(sampler) is not None
            assert connection_source(actor)[0] == connection_source(sampler)[0]
            def _begin_idle():
                actor.execute("BEGIN")
                actor.execute("SELECT 1").fetchone()

            _call_deidentified("setup", _begin_idle)
            with probe.observe("parser_admit"):
                def idle_pause(*args, **kwargs):
                    for _ in range(3):
                        probe.sample(sampler)
                probe.execute(idle_pause, SimpleNamespace(connection=actor), "SELECT 1")
            _call_deidentified("rollback", actor.rollback)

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
    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    def _setup_unobs():
        with database.connect() as admin:
            ver = int(admin.execute("SHOW server_version_num").fetchone()[0])
            assert 160000 <= ver < 170000
            admin.execute("CREATE TABLE probe_unobs (id integer PRIMARY KEY, value integer)")
            admin.execute("INSERT INTO probe_unobs VALUES (1, 0)")
            return ver

    _call_deidentified("setup", _setup_unobs)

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
        conn_opts = "-c statement_timeout=10000 -c lock_timeout=10000"
        with (
            database.connect(autocommit=False, options=conn_opts) as blocker,
            database.connect(autocommit=False, options=conn_opts) as actor,
            database.connect(autocommit=True, options=conn_opts) as sampler,
        ):
            actor_pid = actor.info.backend_pid
            blocker.execute("SELECT * FROM probe_unobs WHERE id=1 FOR UPDATE").fetchone()

            unobs_started = threading.Event()
            obs_result = []
            worker_errors = []
            err_lock = threading.Lock()

            def record_worker(stage, fn):
                try:
                    fn()
                except AssertionError as exc:
                    with err_lock:
                        worker_errors.append(exc)
                except BaseException as exc:
                    with err_lock:
                        worker_errors.append(_deidentified_error_info(stage, exc))

            def unobserved_update():
                unobs_started.set()
                actor.execute("UPDATE probe_unobs SET value=1 WHERE id=1")

            def observed_select():
                with probe.observe("parser_admit"):
                    obs_result.append(actor.execute("SELECT 1").fetchone())

            t_unobs = threading.Thread(target=record_worker, args=("unobserved_update", unobserved_update))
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

                t_obs = threading.Thread(target=record_worker, args=("observed_select", observed_select))
                t_obs.start()

                deadline = time.monotonic() + 5
                registered = False
                while time.monotonic() < deadline:
                    with probe.lock:
                        registered = any(
                            p_pid == actor_pid and q is not None and q["execute_start_ms"] is not None
                            for _, p_pid, q in probe.pending.values()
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
                try:
                    _cleanup_deidentified("rollback_cleanup", blocker.rollback)
                finally:
                    t_unobs.join(timeout=10)
                    if t_obs is not None:
                        t_obs.join(timeout=10)
            assert not t_unobs.is_alive()
            assert t_obs is not None and not t_obs.is_alive()
            if worker_errors:
                first_error = worker_errors[0]
                if isinstance(first_error, dict):
                    raise RuntimeError(json.dumps(first_error, sort_keys=True)) from None
                raise first_error
            assert obs_result == [(1,)]
            _call_deidentified("rollback", actor.rollback)

        def _verify_unobs():
            with database.connect() as verifier:
                return verifier.execute("SELECT value FROM probe_unobs WHERE id=1").fetchone()

        value_row = _call_deidentified("verify", _verify_unobs)
        assert value_row == (0,)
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
@pytest.mark.parametrize("mode", ["active", "delayed_ready", "idle_before_return", "no_samples"])
def test_pg16_sampler_bypasses_outer_cursor_execute_wrapper(intake_blank_db, monkeypatch, mode):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    real_driver_execute = psycopg.Cursor.execute
    with database.connect() as admin:
        version = int(admin.execute("SHOW server_version_num").fetchone()[0])
        assert 160000 <= version < 170000

    connect_gate = threading.Event()
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    gate = _install_sample_gate(monkeypatch, probe, gated=(mode != "no_samples"))
    connect_errors = _watch_sampler_connect(
        monkeypatch,
        delay_s=0.15 if mode == "delayed_ready" else 0.0,
        release_before_connect=connect_gate if mode == "no_samples" else None,
        ready_event=gate.ready,
        stop_event=probe.stop,
    )
    observations = []
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    with (
        database.connect(options=conn_opts) as connection,
        database.connect(autocommit=True, options=conn_opts) as controller,
    ):
        actor_pid = connection.info.backend_pid
        if mode == "idle_before_return":
            def idle_after_server_execute(cursor, statement, *args, **kwargs):
                result = real_driver_execute(cursor, statement, *args, **kwargs)
                if cursor.connection is connection and probe.operation.get() is not None:
                    _wait_for_backend_state(
                        real_driver_execute,
                        controller,
                        actor_pid,
                        expected_state="idle",
                        timeout=5.0,
                    )
                    gate.done.clear()
                    gate.allow.set()
                    assert gate.done.wait(timeout=5.0), "Background sampler did not sample idle backend"
                return result

            monkeypatch.setattr(psycopg.Cursor, "execute", idle_after_server_execute)

        probe.install()
        try:
            wrapped_execute = psycopg.Cursor.execute

            def observe(cursor, statement, *args, **kwargs):
                start = time.monotonic()
                try:
                    return wrapped_execute(cursor, statement, *args, **kwargs)
                finally:
                    observations.append((str(statement), (time.monotonic() - start) * 1000))

            with monkeypatch.context() as patch:
                patch.setattr(psycopg.Cursor, "execute", observe)
                if mode in ("active", "delayed_ready"):
                    assert gate.ready.wait(timeout=5.0), "Background sampler did not become ready"
                    assert not connect_errors, (
                        f"Background sampler connect failed: {json.dumps(connect_errors, sort_keys=True)}"
                    )
                    lock_keys = ((actor_pid << 8) | 1, (actor_pid << 8) | 2)
                    worker_errors = []
                    abort_event = threading.Event()

                    def drive_active_samples(active_op, release_lock):
                        try:
                            for expected_qid, key in zip((1, 2), lock_keys, strict=True):
                                _wait_for_pending_query(
                                    probe,
                                    actor_pid=actor_pid,
                                    operation=active_op,
                                    query_id=expected_qid,
                                    timeout=5.0,
                                    abort_event=abort_event,
                                )
                                _wait_for_backend_state(
                                    real_driver_execute,
                                    controller,
                                    actor_pid,
                                    expected_state="active",
                                    disallow_wait_type="Lock",
                                    timeout=5.0,
                                    abort_event=abort_event,
                                )
                                gate.done.clear()
                                gate.allow.set()
                                assert gate.done.wait(timeout=5.0), (
                                    f"Background sampler did not finish sample for query {expected_qid}"
                                )
                                release_lock(key)
                        except AssertionError as exc:
                            worker_errors.append(exc)
                        except BaseException as exc:
                            worker_errors.append(_deidentified_error_info("active_controller", exc))
                        finally:
                            for key in lock_keys:
                                try:
                                    _call_deidentified("advisory_lock_cleanup", release_lock, key)
                                except Exception as exc:
                                    worker_errors.append(_deidentified_error_info("advisory_lock_cleanup", exc))

                    with _controller_advisory_locks(
                        real_driver_execute, controller, lock_keys, timeout=5.0
                    ) as release_lock:
                        with probe.observe("parser_admit") as active_op:
                            controller_thread = threading.Thread(
                                target=drive_active_samples,
                                args=(active_op, release_lock),
                                name="parser-timing-active-controller",
                            )
                            controller_thread.start()
                            try:
                                assert connection.execute(
                                    _ACTIVE_GATE_SQL, (lock_keys[0], lock_keys[0])
                                ).fetchone() == (True,)
                                assert connection.execute(
                                    _ACTIVE_GATE_SQL, (lock_keys[1], lock_keys[1])
                                ).fetchone() == (True,)
                            finally:
                                abort_event.set()
                                gate.release.set()
                                gate.allow.set()
                                controller_thread.join(timeout=10)
                            assert not controller_thread.is_alive()
                            if worker_errors:
                                first_error = worker_errors[0]
                                if isinstance(first_error, dict):
                                    raise RuntimeError(
                                        json.dumps(first_error, sort_keys=True)
                                    ) from None
                                raise first_error
                elif mode == "idle_before_return":
                    assert gate.ready.wait(timeout=5.0), "Background sampler did not become ready"
                    assert not connect_errors, (
                        f"Background sampler connect failed: {json.dumps(connect_errors, sort_keys=True)}"
                    )
                    with probe.observe("parser_admit"):
                        assert connection.execute("/* WITH observed AS MATERIALIZED */ SELECT 1").fetchone() == (1,)
                        assert connection.execute("/* WITH observed AS MATERIALIZED */ SELECT 2").fetchone() == (2,)
                else:
                    with probe.observe("parser_admit"):
                        assert connection.execute("/* WITH observed AS MATERIALIZED */ SELECT 1").fetchone() == (1,)
                        assert connection.execute("/* WITH observed AS MATERIALIZED */ SELECT 2").fetchone() == (2,)
                    connect_gate.set()
                    assert gate.ready.wait(timeout=5.0), "Delayed background sampler did not connect cleanly"
                    assert not connect_errors, (
                        f"Background sampler connect failed: {json.dumps(connect_errors, sort_keys=True)}"
                    )
        finally:
            probe.stop.set()
            connect_gate.set()
            gate.release.set()
            gate.allow.set()
            probe.close()

    receipt = probe.receipt()
    op = receipt["operations"][0]
    assert receipt["sampler"]["stopped"] is True
    assert receipt["sampler"]["errors"] == []
    assert None not in _read_waits(receipt).values()
    assert len(observations) == 2 == op["sql_count"] == op["deadline_sql_count"]
    assert not any("pg_stat_activity" in stmt for stmt, _ in observations)
    budget_sql = ["WITH observed AS MATERIALIZED" in stmt for stmt, _ in observations]
    assert budget_sql == [True, True]
    assert any(left and right for left, right in zip(budget_sql, budget_sql[1:], strict=False))
    assert receipt["connections"] == [{"connection": 1, "server_version_num": version}]
    assert probe.unobserved_intervals == []
    if mode in ("active", "delayed_ready"):
        assert receipt["sampler"]["attempts"] == 2
        assert receipt["sampler"]["query_ms"] > 0
        assert [q["wait"]["status"] for q in op["queries"]] == ["sampled_no_lock", "sampled_no_lock"]
        assert all(
            q["wait"]["known_samples"] == 1 and q["wait"]["unknown_samples"] == 0
            for q in op["queries"]
        )
    elif mode == "idle_before_return":
        assert receipt["sampler"]["attempts"] == 2
        assert receipt["sampler"]["query_ms"] > 0
        assert [q["wait"]["status"] for q in op["queries"]] == ["unknown", "unknown"]
        assert all(
            q["wait"]["samples"] == 1
            and q["wait"]["known_samples"] == 0
            and q["wait"]["unknown_samples"] == 1
            for q in op["queries"]
        )
    else:
        assert receipt["sampler"]["attempts"] == 0
        assert receipt["sampler"]["query_ms"] == 0
        assert [q["wait"]["status"] for q in op["queries"]] == ["unknown", "unknown"]
        assert all(
            q["wait"]["samples"] == 0
            and q["wait"]["known_samples"] == 0
            and q["wait"]["unknown_samples"] == 0
            for q in op["queries"]
        )


@pytest.mark.requires_live_env
def test_pg16_watch_sampler_connect_gate_timeout_refuses_connect_and_cleans_up(
    intake_blank_db, monkeypatch
):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    real_connect = psycopg.connect
    real_sampler_connects = []

    def spy_connect(*args, **kwargs):
        if kwargs.get("application_name") == "parser-timing-sampler":
            real_sampler_connects.append(time.monotonic())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", spy_connect)

    connect_gate = threading.Event()
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    gate = _install_sample_gate(monkeypatch, probe, gated=False)
    connect_errors = _watch_sampler_connect(
        monkeypatch,
        release_before_connect=connect_gate,
        ready_event=gate.ready,
        gate_timeout=0.15,
        stop_event=probe.stop,
    )
    observations = []
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    start = time.monotonic()
    with (
        database.connect(options=conn_opts) as connection,
        database.connect(autocommit=True, options=conn_opts) as verifier,
    ):
        probe.install()
        try:
            wrapped_execute = psycopg.Cursor.execute

            def observe(cursor, statement, *args, **kwargs):
                t0 = time.monotonic()
                try:
                    return wrapped_execute(cursor, statement, *args, **kwargs)
                finally:
                    observations.append((str(statement), (time.monotonic() - t0) * 1000))

            with monkeypatch.context() as patch:
                patch.setattr(psycopg.Cursor, "execute", observe)
                with probe.observe("parser_admit"):
                    assert connection.execute(
                        "/* WITH observed AS MATERIALIZED */ SELECT pg_sleep(0.25) IS NOT NULL"
                    ).fetchone() == (True,)
                    assert connection.execute(
                        "/* WITH observed AS MATERIALIZED */ SELECT 2"
                    ).fetchone() == (2,)
            assert gate.ready.wait(timeout=2.0)
        finally:
            probe.stop.set()
            connect_gate.set()
            gate.release.set()
            gate.allow.set()
            probe.close()
        active_samplers = verifier.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname=current_database() AND application_name='parser-timing-sampler'"
        ).fetchone()[0]
    elapsed = time.monotonic() - start
    receipt = probe.receipt()
    op = receipt["operations"][0]
    assert elapsed < 3.0
    assert real_sampler_connects == []
    assert connect_errors == [
        {"stage": "connect_gate_timeout", "class": "TimeoutError", "sqlstate": None}
    ]
    assert receipt["sampler"]["stopped"] is True
    assert probe.thread is not None and not probe.thread.is_alive()
    assert receipt["sampler"]["errors"] == [{"class": "TimeoutError", "sqlstate": None}]
    assert receipt["sampler"]["attempts"] == 0
    assert receipt["sampler"]["query_ms"] == 0
    assert active_samplers == 0
    assert len(observations) == 2 == op["sql_count"] == op["deadline_sql_count"]
    assert not any("pg_stat_activity" in stmt for stmt, _ in observations)
    assert [q["wait"]["status"] for q in op["queries"]] == ["unknown", "unknown"]
    assert all(
        q["wait"]["samples"] == 0
        and q["wait"]["known_samples"] == 0
        and q["wait"]["unknown_samples"] == 0
        for q in op["queries"]
    )


@pytest.mark.requires_live_env
@pytest.mark.parametrize("race", ["wait_timeout", "is_set_late", "is_set_stopped", "is_set_on_time"])
def test_pg16_watch_sampler_connect_late_open_after_final_wait_timeout_refuses_connect(
    intake_blank_db, monkeypatch, race
):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    real_connect = psycopg.connect
    real_sampler_connects = []

    def spy_connect(*args, **kwargs):
        if kwargs.get("application_name") == "parser-timing-sampler":
            real_sampler_connects.append(time.monotonic())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", spy_connect)

    class LateOpenGate:
        def __init__(self):
            self._event = threading.Event()
            self.wait_timed_out = threading.Event()
            self.allow_return = threading.Event()
            self.entered_at = None

        def is_set(self):
            if race != "wait_timeout":
                self.entered_at = time.monotonic()
                self.wait_timed_out.set()
                assert self.allow_return.wait(timeout=2.0)
            return self._event.is_set()

        def set(self):
            self._event.set()

        def wait(self, timeout=None):
            result = self._event.wait(timeout=timeout)
            if not result:
                self.wait_timed_out.set()
                # Hold thread after timeout so main thread opens the gate before wait() returns.
                assert self.allow_return.wait(timeout=2.0)
            return result

    late_gate = LateOpenGate()
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    gate = _install_sample_gate(monkeypatch, probe, gated=True)
    connect_errors = _watch_sampler_connect(
        monkeypatch,
        release_before_connect=late_gate,
        ready_event=gate.ready,
        gate_timeout=1.0 if race == "is_set_on_time" else 0.008,
        stop_event=probe.stop,
    )
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    with (
        database.connect(options=conn_opts) as connection,
        database.connect(autocommit=True, options=conn_opts) as verifier,
    ):
        probe.install()
        try:
            with probe.observe("parser_admit"):
                assert connection.execute(
                    "/* WITH observed AS MATERIALIZED */ SELECT 1"
                ).fetchone() == (1,)
                assert late_gate.wait_timed_out.wait(timeout=2.0)
                if race in ("is_set_late", "is_set_stopped"):
                    # is_set was entered with positive remaining; resume only past the deadline.
                    time.sleep(max(0, late_gate.entered_at + 0.020 - time.monotonic()))
                if race == "is_set_stopped":
                    probe.stop.set()
                late_gate.set()
                late_gate.allow_return.set()
                assert gate.ready.wait(timeout=2.0)
                assert connection.execute(
                    "/* WITH observed AS MATERIALIZED */ SELECT 2"
                ).fetchone() == (2,)
        finally:
            probe.stop.set()
            late_gate.set()
            late_gate.allow_return.set()
            gate.release.set()
            gate.allow.set()
            probe.close()
        active_samplers = verifier.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname=current_database() AND application_name='parser-timing-sampler'"
        ).fetchone()[0]
    receipt = probe.receipt()
    op = receipt["operations"][0]
    if race == "is_set_on_time":
        assert len(real_sampler_connects) == 1
        assert connect_errors == []
        assert receipt["sampler"]["errors"] == []
    else:
        expected_stage = "connect_gate_stop" if race == "is_set_stopped" else "connect_gate_timeout"
        expected_class = "RuntimeError" if race == "is_set_stopped" else "TimeoutError"
        assert real_sampler_connects == []
        assert connect_errors == [
            {"stage": expected_stage, "class": expected_class, "sqlstate": None}
        ]
        assert receipt["sampler"]["errors"] == [{"class": expected_class, "sqlstate": None}]
    assert receipt["sampler"]["stopped"] is True
    assert probe.thread is not None and not probe.thread.is_alive()
    assert receipt["sampler"]["attempts"] == 0
    assert receipt["sampler"]["query_ms"] == 0
    assert active_samplers == 0
    assert [q["wait"]["status"] for q in op["queries"]] == ["unknown", "unknown"]
    assert all(
        q["wait"]["samples"] == 0
        and q["wait"]["known_samples"] == 0
        and q["wait"]["unknown_samples"] == 0
        for q in op["queries"]
    )


@pytest.mark.requires_live_env
@pytest.mark.parametrize("case", ["stop_before_gate", "stop_during_delay"])
def test_pg16_watch_sampler_connect_stop_before_gate_and_delay_refuses_connect(
    intake_blank_db, monkeypatch, case
):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    monkeypatch.setenv("INTAKE_TEST_DATABASE_URL", database.url())
    real_connect = psycopg.connect
    real_sampler_connects = []

    def spy_connect(*args, **kwargs):
        if kwargs.get("application_name") == "parser-timing-sampler":
            real_sampler_connects.append(time.monotonic())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(psycopg, "connect", spy_connect)

    connect_gate = threading.Event()
    probe = TimingProbe(delay_ms=0, sample_ms=2, sampler="live")
    probe.phase = "call"
    gate = _install_sample_gate(monkeypatch, probe, gated=False)
    connect_errors = _watch_sampler_connect(
        monkeypatch,
        delay_s=0.5 if case == "stop_during_delay" else 0.0,
        release_before_connect=connect_gate if case == "stop_before_gate" else None,
        ready_event=gate.ready,
        gate_timeout=5.0,
        stop_event=probe.stop,
    )
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    with (
        database.connect(options=conn_opts) as connection,
        database.connect(autocommit=True, options=conn_opts) as verifier,
    ):
        probe.install()
        try:
            with probe.observe("parser_admit"):
                assert connection.execute(
                    "/* WITH observed AS MATERIALIZED */ SELECT 1"
                ).fetchone() == (1,)
                probe.stop.set()
                assert gate.ready.wait(timeout=2.0)
        finally:
            probe.stop.set()
            connect_gate.set()
            gate.release.set()
            gate.allow.set()
            probe.close()
        active_samplers = verifier.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname=current_database() AND application_name='parser-timing-sampler'"
        ).fetchone()[0]
    receipt = probe.receipt()
    expected_stage = "connect_gate_stop" if case == "stop_before_gate" else "connect_delay_stop"
    assert real_sampler_connects == []
    assert connect_errors == [
        {"stage": expected_stage, "class": "RuntimeError", "sqlstate": None}
    ]
    assert receipt["sampler"]["stopped"] is True
    assert probe.thread is not None and not probe.thread.is_alive()
    assert receipt["sampler"]["errors"] == [{"class": "RuntimeError", "sqlstate": None}]
    assert receipt["sampler"]["attempts"] == 0
    assert active_samplers == 0
    assert receipt["operations"][0]["queries"][0]["wait"]["status"] == "unknown"


@pytest.mark.requires_live_env
def test_pg16_controller_advisory_locks_bounded_failure_releases_prior_locks(intake_blank_db):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    real_driver_execute = psycopg.Cursor.execute
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    with (
        database.connect(autocommit=True, options=conn_opts) as actor,
        database.connect(autocommit=True, options=conn_opts) as controller,
        database.connect(autocommit=True, options=conn_opts) as other,
        database.connect(autocommit=True, options=conn_opts) as verifier,
    ):
        actor_pid = actor.info.backend_pid
        key1, key2 = (actor_pid << 8) | 1, (actor_pid << 8) | 2
        ctrl_pid = controller.info.backend_pid
        parts = [_advisory_lock_key_parts(key1), _advisory_lock_key_parts(key2)]

        def held_by_pid(pid):
            return verifier.execute(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype='advisory' AND pid=%s AND ((classid, objid) IN ((%s, %s), (%s, %s)))",
                (pid, parts[0][0], parts[0][1], parts[1][0], parts[1][1]),
            ).fetchone()[0]

        _driver_exec(real_driver_execute, other, "SELECT pg_advisory_lock(%s)", (key1,))
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="lock 1/2"):
                with _controller_advisory_locks(
                    real_driver_execute, controller, (key1, key2), timeout=0.15
                ):
                    pytest.fail("Must not acquire lock held by another connection")
            assert time.monotonic() - t0 < 1.5
            assert held_by_pid(ctrl_pid) == 0
        finally:
            _driver_exec(real_driver_execute, other, "SELECT pg_advisory_unlock(%s)", (key1,))

        _driver_exec(real_driver_execute, other, "SELECT pg_advisory_lock(%s)", (key2,))
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="lock 2/2.*released 1 prior lock"):
                with _controller_advisory_locks(
                    real_driver_execute, controller, (key1, key2), timeout=0.15
                ):
                    pytest.fail("Must not acquire lock 2 held by another connection")
            assert time.monotonic() - t0 < 1.5
            assert held_by_pid(ctrl_pid) == 0
        finally:
            _driver_exec(real_driver_execute, other, "SELECT pg_advisory_unlock(%s)", (key2,))

        remaining = verifier.execute(
            "SELECT count(*) FROM pg_locks "
            "WHERE locktype='advisory' AND ((classid, objid) IN ((%s, %s), (%s, %s)))",
            (parts[0][0], parts[0][1], parts[1][0], parts[1][1]),
        ).fetchone()[0]
        assert remaining == 0


@pytest.mark.requires_live_env
@pytest.mark.parametrize("race_mode", ["sleep_past_deadline", "late_sql_return", "controller_fetch", "unlock_before"])
def test_pg16_controller_advisory_locks_deadline_races_refuse_body_and_release_all(
    intake_blank_db, monkeypatch, race_mode
):
    import psycopg

    database = _ControlDatabase(intake_blank_db)
    real_driver_execute = psycopg.Cursor.execute
    real_sleep = time.sleep
    conn_opts = "-c statement_timeout=5000 -c lock_timeout=5000"
    with (
        database.connect(autocommit=True, options=conn_opts) as actor,
        database.connect(autocommit=True, options=conn_opts) as controller,
        database.connect(autocommit=True, options=conn_opts) as other,
        database.connect(autocommit=True, options=conn_opts) as verifier,
    ):
        actor_pid = actor.info.backend_pid
        key1, key2 = (actor_pid << 8) | 1, (actor_pid << 8) | 2
        ctrl_pid = controller.info.backend_pid
        parts = [_advisory_lock_key_parts(key1), _advisory_lock_key_parts(key2)]

        def held_by_pid(pid):
            return verifier.execute(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype='advisory' AND pid=%s AND ((classid, objid) IN ((%s, %s), (%s, %s)))",
                (pid, parts[0][0], parts[0][1], parts[1][0], parts[1][1]),
            ).fetchone()[0]

        body_entered = False
        timeout = 0.08
        tid = threading.get_ident()
        if race_mode == "sleep_past_deadline":
            _driver_exec(real_driver_execute, other, "SELECT pg_advisory_lock(%s)", (key2,))
            released = [False]

            def slow_sleep(seconds):
                if threading.get_ident() == tid and not released[0]:
                    released[0] = True
                    real_sleep(timeout + 0.025)
                    _driver_exec(
                        real_driver_execute, other, "SELECT pg_advisory_unlock(%s)", (key2,)
                    )
                    return
                real_sleep(seconds)

            monkeypatch.setattr(time, "sleep", slow_sleep)
            exec_fn = real_driver_execute
        elif race_mode in ("controller_fetch", "unlock_before"):
            fired, fetch_pending = [], [False]
            original_fetch = psycopg.Cursor.fetchone

            class ControllerFault(RuntimeError):
                sqlstate = "08006"

            def fetch(cursor, *args, **kwargs):
                if cursor.connection is controller and fetch_pending[0]:
                    fetch_pending[0] = False
                    fired.append("controller_fetch")
                    assert held_by_pid(ctrl_pid) == 2  # server acted, client has no result
                    raise ControllerFault("fictional controller diagnostic")
                return original_fetch(cursor, *args, **kwargs)

            def fault_execute(cursor, statement, params=None, *args, **kwargs):
                if (race_mode == "unlock_before" and statement == "SELECT pg_advisory_unlock(%s)"
                        and params == (key2,) and not fired):
                    fired.append("unlock_before")
                    raise ControllerFault("fictional controller diagnostic")
                result = real_driver_execute(cursor, statement, params, *args, **kwargs)
                if (race_mode == "controller_fetch" and "pg_try_advisory_lock" in statement
                        and params == (key2,) and not fired):
                    fetch_pending[0] = True
                return result

            monkeypatch.setattr(psycopg.Cursor, "fetchone", fetch)
            exec_fn = fault_execute
        else:
            delayed = [False]
            saw_both_held = [False]

            def late_return_exec(cursor, statement, params=None, *args, **kwargs):
                result = real_driver_execute(cursor, statement, params, *args, **kwargs)
                if (
                    not delayed[0]
                    and isinstance(statement, str)
                    and "pg_try_advisory_lock" in statement
                    and params == (key2,)
                ):
                    delayed[0] = True
                    saw_both_held[0] = held_by_pid(ctrl_pid) == 2
                    real_sleep(timeout + 0.025)
                return result

            exec_fn = late_return_exec

        try:
            with pytest.raises(RuntimeError if race_mode in ("controller_fetch", "unlock_before") else TimeoutError) as caught:
                with _controller_advisory_locks(
                    exec_fn, controller, (key1, key2), timeout=timeout
                ) as release:
                    body_entered = True
                    if race_mode == "unlock_before":
                        release(key2)
        finally:
            if race_mode == "sleep_past_deadline" and not released[0]:
                _driver_exec(real_driver_execute, other, "SELECT pg_advisory_unlock(%s)", (key2,))

        assert body_entered is (race_mode == "unlock_before")
        assert controller.closed is False  # cleanup proof precedes outer connection close
        if race_mode in ("controller_fetch", "unlock_before"):
            assert fired == [race_mode]
            assert json.loads(str(caught.value)) == {
                "stage": "advisory_lock_acquire" if race_mode == "controller_fetch" else "advisory_lock_release",
                "class": "ControllerFault", "sqlstate": "08006",
            }
        if race_mode == "late_sql_return":
            assert saw_both_held[0] is True
        assert held_by_pid(ctrl_pid) == 0
        # Another connection must be able to acquire both locks immediately.
        reacquired = []
        try:
            for key in (key1, key2):
                row = _driver_exec(
                    real_driver_execute,
                    other,
                    "SELECT pg_try_advisory_lock(%s)",
                    (key,),
                    fetch=True,
                )
                assert row == (True,)
                reacquired.append(key)
        finally:
            for key in reversed(reacquired):
                _driver_exec(real_driver_execute, other, "SELECT pg_advisory_unlock(%s)", (key,))
        remaining = verifier.execute(
            "SELECT count(*) FROM pg_locks "
            "WHERE locktype='advisory' AND ((classid, objid) IN ((%s, %s), (%s, %s)))",
            (parts[0][0], parts[0][1], parts[1][0], parts[1][1]),
        ).fetchone()[0]
        assert remaining == 0


def test_live_control_failures_are_deidentified_without_raw_markers(tmp_path, monkeypatch):
    import psycopg

    marker = "FICTIONAL_DIAG_MARKER_9F3A7C"

    # 1. Nested control pytest: setup, call/rollback, teardown failures stay non-zero with zero raw text.
    setup_file = tmp_path / "test_nested_setup.py"
    setup_file.write_text(f"""
import sys, pytest
@pytest.fixture
def broken():
    print("{marker}")
    print("{marker}", file=sys.stderr)
    raise RuntimeError("{marker}")
def test_a(broken):
    pass
""")
    with pytest.raises(AdmissionNeverReached) as setup_exc:
        _run_nested_control_pytest(
            setup_file, tmp_path / "setup.jsonl", "unused", delay_ms=0, sampler="off"
        )
    setup_diag = json.loads(str(setup_exc.value))
    assert marker not in str(setup_exc.value)
    assert marker not in (tmp_path / "setup.jsonl").read_text(encoding="utf-8")
    assert setup_diag["stage"] == "setup"
    assert setup_diag["exit_code"] == 1
    assert setup_diag["error_class"] == "RuntimeError"

    call_file = tmp_path / "test_nested_call.py"
    call_file.write_text(f"""
import sys
def test_a():
    print("{marker}")
    print("{marker}", file=sys.stderr)
    raise ValueError("{marker}")
""")
    with pytest.raises(AssertionError) as call_exc:
        _run_nested_control_pytest(
            call_file, tmp_path / "call.jsonl", "unused", delay_ms=0, sampler="off"
        )
    call_diag = json.loads(str(call_exc.value))
    assert marker not in str(call_exc.value)
    assert marker not in (tmp_path / "call.jsonl").read_text(encoding="utf-8")
    assert call_diag["stage"] == "call"
    assert call_diag["exit_code"] == 1
    assert call_diag["error_class"] == "ValueError"

    teardown_file = tmp_path / "test_nested_teardown.py"
    teardown_file.write_text(f"""
import sys, pytest
@pytest.fixture
def boom():
    yield
    print("{marker}")
    print("{marker}", file=sys.stderr)
    raise RuntimeError("{marker}")
def test_a(boom):
    pass
""")
    with pytest.raises(AssertionError) as td_exc:
        _run_nested_control_pytest(
            teardown_file, tmp_path / "teardown.jsonl", "unused", delay_ms=0, sampler="off"
        )
    td_diag = json.loads(str(td_exc.value))
    assert marker not in str(td_exc.value)
    assert marker not in (tmp_path / "teardown.jsonl").read_text(encoding="utf-8")
    assert td_diag["stage"] == "teardown"
    assert td_diag["exit_code"] == 1
    assert td_diag["error_class"] == "RuntimeError"

    # Outer pytest running the nested helper must exit non-zero without leaking the marker.
    outer_file = tmp_path / "test_outer_nested.py"
    outer_file.write_text(f"""
from pathlib import Path
from tests.tooling.test_native_intake_parser_timing import _run_nested_control_pytest
def test_outer():
    _run_nested_control_pytest(
        Path({str(call_file)!r}),
        Path({str(tmp_path / "outer.jsonl")!r}),
        "unused",
        delay_ms=0,
        sampler="off",
    )
""")
    outer_res = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", str(outer_file)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert outer_res.returncode == 1
    assert marker not in outer_res.stdout + outer_res.stderr

    # 2. _watch_sampler_connect redacts driver errors.
    class FakeDriverError(RuntimeError):
        sqlstate = "08006"

    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *a, **kw: (_ for _ in ()).throw(FakeDriverError(marker)),
    )
    connect_errors = _watch_sampler_connect(monkeypatch)
    with pytest.raises(FakeDriverError):
        psycopg.connect(application_name="parser-timing-sampler")
    assert connect_errors == [
        {"stage": "connect", "class": "FakeDriverError", "sqlstate": "08006"}
    ]
    assert marker not in json.dumps(connect_errors)

    # 3. _controller_advisory_locks redacts acquire and cleanup driver errors with no __cause__/__context__.
    class FakeSqlError(RuntimeError):
        sqlstate = "57P01"

    class DummyCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def fetchone(self):
            return (True,)

    dummy_conn = SimpleNamespace(cursor=lambda: DummyCursor(), closed=False)
    dummy_conn.close = lambda: setattr(dummy_conn, "closed", True)

    def fail_acquire(cursor, statement, params=None):
        raise FakeSqlError(marker)

    with pytest.raises(RuntimeError) as acq_exc:
        with _controller_advisory_locks(fail_acquire, dummy_conn, (101,), timeout=0.5):
            pytest.fail("Should not enter body")
    assert acq_exc.value.__cause__ is None and acq_exc.value.__context__ is None
    assert marker not in str(acq_exc.value)
    assert json.loads(str(acq_exc.value)) == {
        "class": "FakeSqlError",
        "sqlstate": "57P01",
        "stage": "advisory_lock_acquire",
    }

    def fail_cleanup(cursor, statement, params=None):
        if "pg_advisory_unlock" in statement:
            raise FakeSqlError(marker)
        return None

    with pytest.raises(RuntimeError) as cln_exc:
        with _controller_advisory_locks(fail_cleanup, dummy_conn, (101,), timeout=0.5):
            pass
    assert cln_exc.value.__cause__ is None and cln_exc.value.__context__ is None
    assert marker not in str(cln_exc.value)
    assert json.loads(str(cln_exc.value)) == {
        "class": "FakeSqlError",
        "sqlstate": "57P01",
        "stage": "advisory_lock_release",
    }
    assert dummy_conn.closed

    # 4. _raise_deidentified_control_error on rollback stage preserves class/sqlstate/stage without marker.
    class FakeRollbackError(RuntimeError):
        sqlstate = "40001"

    with pytest.raises(RuntimeError) as rb_exc:
        _raise_deidentified_control_error("rollback", FakeRollbackError(marker))
    assert rb_exc.value.__cause__ is None and rb_exc.value.__context__ is None
    assert marker not in str(rb_exc.value)
    assert json.loads(str(rb_exc.value)) == {
        "class": "FakeRollbackError",
        "sqlstate": "40001",
        "stage": "rollback",
    }


@pytest.mark.requires_live_env
@pytest.mark.parametrize("fault", [
    "setup_connect", "connect", "execute", "fetch", "rollback", "rollback_cleanup",
    "commit", "close", "execute_and_rollback", "background_rollback_and_cleanup",
    "controller_fetch", "unlock_before",
])
def test_pg16_actual_wait_control_driver_failures_are_deidentified(tmp_path, intake_blank_db, fault):
    """Inject at the real public control entry, not just the projection helpers."""
    marker = "FICTIONAL_DIRECT_DRIVER_72C19A"
    source = tmp_path / "test_actual_control.py"
    cleanup = tmp_path / "cleanup.json"
    source.write_text('''
import json, threading
from pathlib import Path
import psycopg, pytest
from tests.conftest import intake_blank_db, intake_pg_server
from tests.tooling import test_native_intake_parser_timing as timing

class DriverFault(RuntimeError):
    sqlstate = "08006"
class ExitFault(RuntimeError):
    sqlstate = "40001"
def diagnostic():
    return "".join(("FICTIONAL_DIRECT_", "DRIVER_72C19A"))

@pytest.fixture(scope="session", autouse=True)
def setup_fault():
    with pytest.MonkeyPatch.context() as patch:
        if FAULT == "setup_connect":
            def failed_connect(*args, **kwargs):
                raise DriverFault(diagnostic())
            patch.setattr(psycopg, "connect", failed_connect)
        yield

def test_actual(intake_blank_db, monkeypatch):
    fault = FAULT
    original_connect = intake_blank_db.connect
    original_execute = psycopg.Connection.execute
    original_fetch = psycopg.Cursor.fetchone
    original_rollback = psycopg.Connection.rollback
    original_commit = psycopg.Connection.commit
    original_close = psycopg.Connection.close
    original_cursor_execute = psycopg.Cursor.execute
    connections, fired, sink = [], set(), {}
    gate_rollback_calls = [0]
    def connect(**kwargs):
        if fault == "connect" and len(connections) == 1 and "connect" not in fired:
            fired.add("connect")
            raise DriverFault(diagnostic())
        connection = original_connect(**kwargs)
        connections.append(connection)
        return connection
    def execute(connection, statement, *args, **kwargs):
        if statement == timing._ACTIVE_GATE_SQL and fault in ("execute", "execute_and_rollback"):
            fired.add("execute")
            raise DriverFault(diagnostic())
        return original_execute(connection, statement, *args, **kwargs)
    def cursor_execute(cursor, statement, *args, **kwargs):
        if (fault == "unlock_before" and statement == "SELECT pg_advisory_unlock(%s)"
                and "unlock_before" not in fired):
            fired.add("unlock_before")
            raise DriverFault(diagnostic())
        return original_cursor_execute(cursor, statement, *args, **kwargs)
    def fetch(cursor, *args, **kwargs):
        if (fault == "controller_fetch" and len(connections) >= 4
                and cursor.connection is connections[3] and "controller_fetch" not in fired):
            fired.add("controller_fetch")
            raise DriverFault(diagnostic())
        if (fault == "fetch" and len(connections) >= 3
                and cursor.connection is connections[2] and "fetch" not in fired):
            fired.add("fetch")
            raise DriverFault(diagnostic())
        return original_fetch(cursor, *args, **kwargs)
    def rollback(connection, *args, **kwargs):
        if fault in ("rollback_cleanup", "background_rollback_and_cleanup") and len(connections) >= 5 and connection is connections[4]:
            gate_rollback_calls[0] += 1
            if gate_rollback_calls[0] <= 2 and (fault == "background_rollback_and_cleanup" or gate_rollback_calls[0] == 2):
                fired.add("rollback" if gate_rollback_calls[0] == 1 else "rollback_cleanup")
                raise (DriverFault if gate_rollback_calls[0] == 1 else ExitFault)(diagnostic())
        if fault == "execute_and_rollback" and len(connections) >= 3 and connection is connections[2]:
            fired.add("rollback_cleanup")
            raise ExitFault(diagnostic())
        if fault == "rollback" and len(connections) >= 3 and connection is connections[2] and "rollback" not in fired:
            fired.add("rollback")
            raise DriverFault(diagnostic())
        return original_rollback(connection, *args, **kwargs)
    def commit(connection, *args, **kwargs):
        if fault == "commit" and connection is connections[0]:
            fired.add("commit")
            raise ExitFault(diagnostic())
        return original_commit(connection, *args, **kwargs)
    def close(connection, *args, **kwargs):
        result = original_close(connection, *args, **kwargs)
        if fault == "close" and connection is connections[0] and "close" not in fired:
            fired.add("close")
            raise ExitFault(diagnostic())
        return result
    def forbidden_exit(connection, *args):
        if connection in connections:
            raise AssertionError("Direct controller used driver context exit")
        return original_exit(connection, *args)
    original_exit = psycopg.Connection.__exit__
    original_run = timing._run_pg16_wait_controls
    def run(*args, **kwargs):
        return original_run(*args, **kwargs, receipt_sink=sink)
    monkeypatch.setattr(intake_blank_db, "connect", connect)
    monkeypatch.setattr(psycopg.Connection, "execute", execute)
    monkeypatch.setattr(psycopg.Cursor, "fetchone", fetch)
    monkeypatch.setattr(psycopg.Connection, "rollback", rollback)
    monkeypatch.setattr(psycopg.Connection, "commit", commit)
    monkeypatch.setattr(psycopg.Connection, "close", close)
    monkeypatch.setattr(psycopg.Cursor, "execute", cursor_execute)
    monkeypatch.setattr(psycopg.Connection, "__exit__", forbidden_exit)
    monkeypatch.setattr(timing, "_run_pg16_wait_controls", run)
    try:
        timing.test_pg16_wait_controls(intake_blank_db, monkeypatch, "lock" if fault in ("rollback", "rollback_cleanup", "background_rollback_and_cleanup") else "no_lock")
    finally:
        receipt = sink.get("receipt", {})
        Path(CLEANUP).write_text(json.dumps({
            "closed": all(c.closed for c in connections),
            "fired": sorted(fired),
            "stopped": receipt.get("sampler", {}).get("stopped"),
            "thread_alive": any(t.is_alive() and (t.name == "parser-timing-sampler" or t.name.startswith("ThreadPoolExecutor")) for t in threading.enumerate()),
        }))
'''.replace("FAULT", repr(fault)).replace("CLEANUP", repr(str(cleanup))))
    junit = os.memfd_create("direct-control-junit")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "--tb=long",
             "-c", str(ROOT / "pyproject.toml"), f"--rootdir={tmp_path}",
             f"--junitxml=/dev/fd/{junit}", str(source)],
            cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT),
                           "INTAKE_TEST_DATABASE_URL": intake_blank_db.url()},
            pass_fds=(junit,), capture_output=True, text=True, timeout=120,
        )
        with os.fdopen(os.dup(junit), "rb") as stream:
            stream.seek(0)
            raw_junit = stream.read()
        cases = _parse_junit(raw_junit)[0]
    finally:
        os.close(junit)
    assert not (tmp_path / "direct.xml").exists()
    assert marker not in json.dumps(cases)
    if fault == "setup_connect":
        # The unchanged shared fixture puts raw driver details in its skip.
        # They stay in memory only; the existing JUnit projection discards them.
        assert result.returncode == 0 and cases[0]["outcome"] == "skipped"
        assert marker.encode() in raw_junit
        rc, records, text = _run_nested_control_pytest(
            source, tmp_path / "nested.jsonl", intake_blank_db.url(), delay_ms=0, sampler="off",
        )
        assert rc == 0 and marker not in text
        assert not any(row.get("phase") == "call" for row in records)
        return
    assert result.returncode == 1
    junit_text = raw_junit.decode()
    assert marker not in result.stdout + result.stderr + junit_text
    expected_stage = {"connect": "connect", "execute": "execute_or_fetch", "fetch": "execute_or_fetch",
                      "rollback": "rollback", "rollback_cleanup": "rollback_cleanup", "commit": "commit",
                      "close": "close", "execute_and_rollback": "execute_or_fetch",
                      "background_rollback_and_cleanup": "rollback", "controller_fetch": "advisory_lock_acquire",
                      "unlock_before": "advisory_lock_release"}[fault]
    assert expected_stage in junit_text
    assert ("ExitFault" if fault in ("commit", "close", "rollback_cleanup") else "DriverFault") in junit_text
    assert ("40001" if fault in ("commit", "close", "rollback_cleanup") else "08006") in junit_text
    if fault in ("execute_and_rollback", "background_rollback_and_cleanup"):
        assert "rollback_cleanup" in junit_text and "ExitFault" in junit_text and "40001" in junit_text
    audit = json.loads(cleanup.read_text())
    assert audit["closed"] and not audit["thread_alive"]
    assert audit["stopped"] is True or fault in ("commit", "close")
    expected_fired = {"execute_and_rollback": ["execute", "rollback_cleanup"],
                      "background_rollback_and_cleanup": ["rollback", "rollback_cleanup"]}.get(fault, [fault])
    assert audit["fired"] == expected_fired
    summary = _summarize_nested_control_failure(result.returncode, [], cases)
    assert summary["exit_code"] == 1 and marker not in json.dumps(summary)
    with pytest.raises(AssertionError) as caught:
        _run_nested_control_pytest(source, tmp_path / "nested.jsonl", intake_blank_db.url(), delay_ms=0, sampler="off")
    assert marker not in str(caught.value) + (tmp_path / "nested.jsonl").read_text()
    assert json.loads(str(caught.value))["exit_code"] == 1
    audit = json.loads(cleanup.read_text())
    assert audit["closed"] and not audit["thread_alive"]
    assert audit["stopped"] is True or fault in ("commit", "close")


@pytest.mark.requires_live_env
@pytest.mark.parametrize("mode", ["lock", "55P03_before_the_root", "57014_before_the_root"])
def test_pg16_wait_controls_with_post_ready_sampling_delay(intake_blank_db, monkeypatch, mode):
    _run_pg16_wait_controls(intake_blank_db, monkeypatch, mode, post_ready_delay_s=0.25)


@pytest.mark.requires_live_env
def test_pg16_wait_controls_missing_lock_sample_exits_bounded_with_unknown(
    intake_blank_db, monkeypatch
):
    sink = {}
    t0 = time.monotonic()
    with pytest.raises(AssertionError, match="Lock sample"):
        _run_pg16_wait_controls(
            intake_blank_db,
            monkeypatch,
            "55P03_before_the_root",
            post_ready_delay_s=2.0,
            lock_wait_timeout=5.0,
            lock_sample_timeout=0.20,
            receipt_sink=sink,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    receipt = sink["receipt"]
    probe = sink["probe"]
    assert receipt["sampler"]["stopped"] is True
    assert probe.thread is None or not probe.thread.is_alive()
    assert receipt["operations"][0]["queries"][0]["wait"]["status"] == "unknown"
    with _ControlDatabase(intake_blank_db).connect(
        autocommit=True, options="-c statement_timeout=5000"
    ) as verifier:
        residual = verifier.execute(
            "SELECT count(*) FROM pg_locks l "
            "LEFT JOIN pg_database d ON d.oid = l.database "
            "WHERE l.pid <> pg_backend_pid() "
            "AND (d.datname = current_database() OR l.locktype = 'advisory') "
            "AND l.locktype IN ('advisory', 'tuple', 'transactionid')"
        ).fetchone()[0]
    assert residual == 0


class AdmissionNeverReached(AssertionError):
    """The product's own fixtures failed first. A kept JUnit receipt has this name alone, never the output."""


def _run_nested_control_pytest(
    source: Path,
    output: Path,
    dsn: str,
    *,
    delay_ms: float = 6,
    sampler: str = "live",
) -> tuple[int, list[dict], str]:
    junit = os.memfd_create("control-6ms-junit")
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
                "-o", "junit_family=legacy", "-p", "no:cacheprovider",
                "-c", str(ROOT / "pyproject.toml"), f"--rootdir={source.parent}",
                f"--junitxml=/dev/fd/{junit}",
                "-p", "tests.support.native_intake_parser_timing",
                f"--parser-timing-output={output}",
                f"--parser-timing-delay-ms={delay_ms}",
                f"--parser-timing-sampler={sampler}",
                str(source),
            ],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT), "INTAKE_TEST_DATABASE_URL": dsn},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(junit,),
            timeout=300,
        )
        with os.fdopen(os.dup(junit), "rb") as stream:
            stream.seek(0)
            parsed = _parse_junit(stream.read())
    finally:
        os.close(junit)
    text = output.read_text(encoding="utf-8") if output.exists() else ""
    records = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    junit_cases = parsed[0] if parsed is not None else None
    diag = _summarize_nested_control_failure(result.returncode, records, junit_cases)
    if diag["stage"] == "setup" or any(
        (row["type"], row.get("phase"), row.get("outcome")) == ("phase", "setup", "failed")
        for row in records
    ):
        raise AdmissionNeverReached(json.dumps({**diag, "stage": "setup"}, sort_keys=True))
    if result.returncode != 0:
        raise AssertionError(json.dumps(diag, sort_keys=True))
    return result.returncode, records, text


@pytest.mark.requires_live_env
def test_pg16_current_checkout_6ms_deadline_expiry_persisted_unchanged(tmp_path):
    """Current-checkout 6ms control; independent from baseline b0c38536 4ms receipt.

    The one root deadline ends the admission in either of two ways, whichever comes
    first: the product's own guard refuses, or PostgreSQL cancels the running SQL.
    """
    dsn = os.environ.get("INTAKE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("INTAKE_TEST_DATABASE_URL is not set")
    source = tmp_path / "test_current_checkout_6ms_expiry_rollback.py"
    source.write_text('''
import pytest
from psycopg.errors import LockNotAvailable, QueryCanceled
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
        with pytest.raises((NativeParserConflict, QueryCanceled, LockNotAvailable)) as raised:
            admit(case)
    finally:
        assert persisted(case) == original
    if raised.type is NativeParserConflict:
        assert str(raised.value) == "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED"
    assert reached == []
''')
    output = tmp_path / "current_checkout_6ms_expiry.jsonl"
    _, records, text = _run_nested_control_pytest(source, output, dsn, delay_ms=6, sampler="live")
    assert "secret" not in text
    tests = [row for row in records if row["type"] == "test"]
    assert len(tests) == 1
    assert tests[0]["sampler"]["stopped"] is True
    assert not tests[0]["sampler"]["errors"]
    admits = [op for op in tests[0]["operations"] if op["kind"] == "parser_admit" and op["phase"] == "call"]
    assert len(admits) == 1
    admit_op = admits[0]
    assert admit_op["parser_enqueue_completed"] is False
    assert admit_op["error"] in ({"class": "NativeParserConflict", "sqlstate": None},
        {"class": "QueryCanceled", "sqlstate": "57014"}, {"class": "LockNotAvailable", "sqlstate": "55P03"})
    # The passing inner test compared a conflict's message. What cancelled a SQL is not known, however late it was.
    conflict = admit_op["error"]["class"] == "NativeParserConflict"
    assert _expiry(admit_op, root_conflict_received=conflict) == {
        "cause": "root_deadline" if conflict else UNKNOWN,
        "evidence": "root_conflict_received_by_test" if conflict else None, "sqlstate": admit_op["error"]["sqlstate"]}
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
    assert budget["initial_sql_deadline_past_root_ms"] <= 1
    assert operation["root_remaining_end_ms"] <= 750
    # A SQL deadline which starts beyond the 750ms root, or has no clock, is visible.
    late = SimpleNamespace(_monotonic_deadline=time.monotonic() + .750, deadline=datetime.now(UTC) + timedelta(seconds=5))
    assert 4000 < sql_deadline_past_root(late) <= 4251
    assert sql_deadline_past_root(SimpleNamespace(_monotonic_deadline=0, deadline=None)) is None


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
        assert None not in _read_waits(receipt).values()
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
    assert "app_db" not in before and "127.0.0.1" not in before
    # Timing floats hold arbitrary digits, so only non-float values can prove a port leak.
    assert "5432" not in json.dumps(json.loads(before, parse_float=lambda _: None))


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
    assert records[0] == {"type": "run", "run_id": None}  # no ID was given, so none is claimed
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


def test_sampler_start_failure_preserves_real_pytest_call_and_receipts(tmp_path):
    (tmp_path / "conftest.py").write_text('''
import threading
start, join = threading.Thread.start, threading.Thread.join
class StartFault(RuntimeError):
    sqlstate = "08006"
def fail_start(self, *args, **kwargs):
    if self.name == "parser-timing-sampler":
        raise StartFault("".join(("FICTIONAL_START_", "DIAGNOSTIC_91")))
    return start(self, *args, **kwargs)
def checked_join(self, *args, **kwargs):
    assert self.ident is not None, "unstarted thread joined"
    return join(self, *args, **kwargs)
threading.Thread.start = fail_start
threading.Thread.join = checked_join
''')
    source = tmp_path / "test_start.py"
    source.write_text('''
from types import SimpleNamespace
import pytest
@pytest.mark.parametrize("fails", [False, True])
def test_call(request, fails):
    probe = request.config.pluginmanager.get_plugin("parser-timing-receipts").probe
    with probe.observe("parser_admit"):
        probe.execute(lambda *args: None, SimpleNamespace(connection=object()), "SELECT 1")
    assert not fails
''')
    output = tmp_path / "start.jsonl"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", f"--rootdir={tmp_path}",
         "-p", "tests.support.native_intake_parser_timing", f"--parser-timing-output={output}", str(source)],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 1
    assert "INTERNALERROR" not in result.stdout + result.stderr
    assert "unstarted thread joined" not in result.stdout + result.stderr
    text = output.read_text()
    assert "FICTIONAL_START_DIAGNOSTIC_91" not in text + result.stdout + result.stderr
    rows = [json.loads(line) for line in text.splitlines()]
    assert rows[-1]["exitstatus"] == 1
    assert rows[-1]["phase_counts"] == {
        "setup:passed": 2, "call:passed": 1, "call:failed": 1, "teardown:passed": 2,
    }
    tests = [row for row in rows if row["type"] == "test"]
    assert len(tests) == 2
    for test in tests:
        assert test["sampler"]["stopped"] is True
        assert test["sampler"]["attempts"] == 0
        assert test["sampler"]["errors"] == [{"class": "StartFault", "sqlstate": "08006"}]
        [operation] = test["operations"]
        assert operation["phase"] == "call" and operation["sql_count"] == 1
        assert operation["queries"][0]["wait"] == {
            "status": "unknown", "samples": 0, "known_samples": 0,
            "categories": {}, "unknown_samples": 0, "lock_wait_ms": None,
        }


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


@pytest.mark.parametrize("gap_ms", [0, 50])
def test_delay_between_publishing_and_the_original_call_is_not_execute_time(monkeypatch, gap_ms):
    """The host may stop the probe after it publishes the pending SQL and before the original call."""
    clock = [0.0]
    monkeypatch.setattr("tests.support.native_intake_parser_timing.time.monotonic", lambda: clock[0])
    probe = TimingProbe(sampler="live")
    probe.phase = "call"
    connection = make_connection(backend_pid=55)
    gaps = []

    class Sampler:
        info = make_info(dbname="postgres", backend_pid=999)

        def execute(self, statement, parameters):
            return SimpleNamespace(fetchall=lambda: [(55, "app_db", "active", "Lock")])

    class GapAfterPublishing:
        """Releasing the lock which published the pending SQL is where the delay happens."""

        def __init__(self, real):
            self.real = real

        def __enter__(self):
            return self.real.__enter__()

        def __exit__(self, *error):
            self.real.__exit__(*error)
            if probe.pending and not gaps:
                gaps.append(clock[0])
                probe.sample(Sampler())
                clock[0] += gap_ms / 1000

    probe.lock = GapAfterPublishing(probe.lock)

    def perform(*args, **kwargs):
        clock[0] += .006
        return "result"

    with probe.observe("parser_admit"):
        assert probe.execute(perform, SimpleNamespace(connection=connection), "SELECT 1") == "result"
    probe.close()
    receipt = probe.receipt()
    assert gaps == [0.0] and receipt["sampler"]["attempts"] == 1
    observed = receipt["operations"][0]["queries"][0]
    assert observed["execute_ms"] == pytest.approx(6)
    assert observed["execute_start_ms"] == pytest.approx(gap_ms)
    assert observed["observer_ms"] == pytest.approx(gap_ms)
    # With no clock movement the sample touches the interval, but its start was not known yet.
    assert observed["wait"]["status"] == "unknown"
    assert observed["wait"]["known_samples"] == 0 and observed["wait"]["categories"] == {}


def test_interruption_before_the_original_call_leaves_no_execute_time(monkeypatch):
    probe = TimingProbe(sampler="off")
    connection = make_connection()
    now, performed, interrupted = probe.now, [], []

    def interrupted_now():
        if probe.pending and not interrupted:
            interrupted.append(True)
            pytest.fail("secret-interruption")
        return now()
    monkeypatch.setattr(probe, "now", interrupted_now)
    with pytest.raises(pytest.fail.Exception), probe.observe("parser_admit"):
        probe.execute(lambda *a: performed.append(a), SimpleNamespace(connection=connection), "SELECT 1")
    monkeypatch.undo()
    probe.close()
    operation = probe.receipt()["operations"][0]
    assert performed == [] and not probe.pending
    assert (operation["sql_count"], operation["incomplete_sql_count"]) == (0, 1)
    assert operation["queries"][0]["execute_start_ms"] is operation["queries"][0]["execute_ms"] is None


def test_server_version_is_read_from_each_observed_connection_and_never_guessed():
    class Closed:
        backend_pid = 3

        @property
        def server_version(self):
            raise RuntimeError("secret-closed")

    def connection(info):
        return type("Connection", (), {"info": info})()

    first, second = (connection(SimpleNamespace(backend_pid=n, server_version=v)) for n, v in ((1, 160009), (2, 160015)))
    unread = [connection(info) for info in (Closed(), SimpleNamespace(backend_pid=4),
        SimpleNamespace(backend_pid=5, server_version=0), SimpleNamespace(backend_pid=6, server_version=True))]
    probe = TimingProbe(sampler="off")
    probe.execute(lambda *a: None, SimpleNamespace(connection=second), "SELECT 1")  # outside any operation
    with probe.observe("parser_admit"):
        for item in (first, second, first, *unread):
            probe.execute(lambda *a: None, SimpleNamespace(connection=item), "SELECT 1")
    probe.close()
    receipt = probe.receipt()
    assert receipt["connections"] == [{"connection": 1, "server_version_num": 160009},
        {"connection": 2, "server_version_num": 160015},
        *({"connection": n, "server_version_num": None} for n in (3, 4, 5, 6))]
    assert [q["connection"] for q in receipt["operations"][0]["queries"]] == [1, 2, 1, 3, 4, 5, 6]
    assert "secret" not in json.dumps(receipt)


BASELINE_SHA = "b0c385360760ced4fee41853db00d540374107c0"
CANDIDATE_SHA = "855efe4e384fbf9ce32951b5607ca2074353fb89"
PROBE_PATH = "tests/support/native_intake_parser_timing.py"
TOOLING_TARGET_NODE = "tests/tooling/test_native_intake_parser_timing.py"
TOOLING_6MS_CONTROL = "test_pg16_current_checkout_6ms_deadline_expiry_persisted_unchanged"
ROLLBACK_HARNESS_NAME = "test_baseline_4ms_rollback.py"
MATRIX_SAMPLE_MS = 10  # one fixed sampling interval for every group
IMPORT_ORIGIN_MODULES = (
    "tests.support.native_intake_parser_timing",
    "tests.conftest",
    "modules.listing.application.native_intake_parser",
    "shared.infrastructure.persistence.postgresql",
)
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
    ROLLBACK_HARNESS_NAME + "::test_baseline_key_after_enqueue_deadline_expiry_persisted_unchanged"
)

_CLEARANCE_STAGES = frozenset({
    "NativeIntakePendingCommands.require_clear",
    "NativeIntakePendingCommands.terminal_closure",
})
_ADMIT_STAGES = _CLEARANCE_STAGES | {
    "NativeParserAdmissionPrerequisites.verify",
    "NativeParserManualInputReader.read",
    "NativeParserManualInputReader.current_authority",
    "NativeAssistedEntryHistory.committed_result_with_command",
}
_CONFIRMED_STAGES = _ADMIT_STAGES | {"NativeIntakeParserOwner._confirm"}


def _contract(kind, operations, stages=frozenset()):
    return {"kind": kind, "operations": operations, "stages": frozenset(stages)}


# What the ORIGINAL test performs when nothing ends it early. A shorter run is
# accepted only with its own deadline evidence, and is then listed as not reached.
NODE_CONTRACTS = {
    MATRIX_NODES[0]: _contract("parser_admit", 1, _CONFIRMED_STAGES),
    MATRIX_NODES[1]: _contract("http", 2, _CLEARANCE_STAGES),
    MATRIX_NODES[2]: _contract("http", 2, _CLEARANCE_STAGES),
    BASELINE_4MS_ROLLBACK_NODE: _contract("parser_admit", 1, _CONFIRMED_STAGES),
    CONTROL_NODES[0]: _contract(None, 0),  # drives the budget directly, never admit/HTTP
    _LOCK_WAIT_NODE: _contract("parser_admit", 1),
    _PURE_RETURN_NODE: _contract("parser_admit", 2, _CONFIRMED_STAGES),
    ROOT_REGRESSION_NODES[0]: _contract("parser_admit", 1, _ADMIT_STAGES),
    ROOT_REGRESSION_NODES[1]: _contract("parser_admit", 1, _CONFIRMED_STAGES),
    ROOT_REGRESSION_NODES[2]: _contract("parser_admit", 1, _CONFIRMED_STAGES),
    ROOT_REGRESSION_NODES[3]: _contract("parser_admit", 2, _CONFIRMED_STAGES),
    ROOT_REGRESSION_NODES[4]: _contract("parser_admit", 1),
    ROOT_REGRESSION_NODES[5]: _contract("parser_admit", 1, _ADMIT_STAGES),
}
# The original tests which compare persisted state before and after, and the comparison
# each one makes. A passing node outside this table proves nothing about rollback.
_ADMISSION_STATE_ASSERTION = "persisted(case) == original"
_REQUEST_STATE_ASSERTION = "snapshot(assisted) == before"
PERSISTED_STATE_ASSERTIONS = {
    MATRIX_NODES[0]: _ADMISSION_STATE_ASSERTION,
    MATRIX_NODES[1]: _REQUEST_STATE_ASSERTION,
    MATRIX_NODES[2]: _REQUEST_STATE_ASSERTION,
    _LOCK_WAIT_NODE: _ADMISSION_STATE_ASSERTION,
    **dict.fromkeys(ROOT_REGRESSION_NODES, _ADMISSION_STATE_ASSERTION),
}
# Original tests which compare the conflict's message: does a pass mean the 750ms root expired?
# [2] and [3] assert that the root was still running when an earlier source approval ran out.
ROOT_CONFLICT_ASSERTIONS = {**dict.fromkeys(ROOT_REGRESSION_NODES[:2], True),
    **dict.fromkeys(ROOT_REGRESSION_NODES[2:5], False)}
BUDGET_CLASS_BY_KIND = {"parser_admit": "NativeParserCommandBudget", "http": "NativeIntakeCommandBudget"}


def _group(label, variant, delay_ms, sampler, nodes, controls=None):
    return {
        "label": label,
        "variant": variant,
        "delay_ms": delay_ms,
        "sampler": sampler,
        "expects_plugin_receipt": sampler != "not_loaded",
        "expected_nodes": None if nodes is None else tuple(nodes),
        "expected_calls": None if nodes is None else len(nodes),
        "controls": controls or {},
    }


MATRIX_GROUP_SPECS = (
    _group("tooling", "submission", 0, "not_loaded", None),
    *(
        _group(f"{variant}-{delay}ms", variant, delay, "live", MATRIX_NODES)
        for delay in (0, 2, 4)
        for variant in ("baseline", "candidate")
    ),
    _group("baseline-4ms-rollback", "baseline", 4, "live", [BASELINE_4MS_ROLLBACK_NODE],
        {BASELINE_4MS_ROLLBACK_NODE: "rollback"}),
    _group("candidate-unloaded", "candidate", 0, "not_loaded", MATRIX_NODES,
        dict.fromkeys(MATRIX_NODES, "unloaded")),
    _group("candidate-sampler-off", "candidate", 0, "off", MATRIX_NODES,
        dict.fromkeys(MATRIX_NODES, "sampler_off")),
    _group("candidate-controls", "candidate", 0, "live", CONTROL_NODES,
        {_LOCK_WAIT_NODE: "lock_wait", _PURE_RETURN_NODE: "no_lock"}),
    _group("sampling-failure", "candidate", 0, "fail", SAMPLING_FAILURE_NODES,
        dict.fromkeys(SAMPLING_FAILURE_NODES, "sampling_failure")),
    _group("root-regressions", "candidate", 0, "live", ROOT_REGRESSION_NODES),
)
SUMMARY_ORDER = [spec["label"] for spec in MATRIX_GROUP_SPECS]
MATRIX_GROUP_BY_LABEL = {spec["label"]: spec for spec in MATRIX_GROUP_SPECS}


def _node_ref(nodeid: str) -> str:
    return hashlib.sha256(nodeid.encode()).hexdigest()


def _fault_properties(spec: dict, nodeid: str) -> tuple[str, str] | None:
    """(reached, rollback) properties which this node must record once it is called."""
    if nodeid == BASELINE_4MS_ROLLBACK_NODE:
        return "baseline_fault_reached", "baseline_rollback_unchanged"
    if spec["variant"] == "candidate" and nodeid in (MATRIX_NODES[0], ROOT_REGRESSION_NODES[5]):
        return "parser_admission_fault_reached", "parser_admission_fault_rollback_unchanged"
    return None  # the b0c38536 node predates these properties

BASELINE_4MS_ROLLBACK_HARNESS = '''import json
import pytest
from psycopg.errors import LockNotAvailable, QueryCanceled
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
            # A cancelled SQL does not say which limit ended it; only the timing receipt can.
            if not isinstance(exc, (QueryCanceled, LockNotAvailable)):
                record_property("baseline_raised_is_deadline", isinstance(exc, NativeParserConflict)
                    and str(exc) == "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED")
            raise
    finally:
        unchanged = persisted(case) == original
        record_property("baseline_fault_reached", json.dumps(reached))
        record_property("baseline_rollback_unchanged", unchanged)
        assert unchanged, "Baseline persisted state mutated after exception!"
'''


# --- Allow-list persistence -------------------------------------------------
# Every matrix file is a projection through one of these closed schemas. Raw
# pytest output and JUnit stay in memory: they carry host names, database
# names/OIDs, session PIDs and connection errors.

UNKNOWN = "unknown"
DEADLINE_SQLSTATES = frozenset({"55P03", "57014"})  # what an expiry can look like, never proof of one
CANCELLED_SQL_CLASSES = frozenset({"QueryCanceled", "LockNotAvailable"})
DEADLINE_ERROR_CLASSES = CANCELLED_SQL_CLASSES | {"NativeParserConflict"}
# The product's own checks raise these for an expired deadline, and for other conflicts too.
REFUSAL_CLASSES = frozenset({"NativeParserConflict", "NativeAssistedEntryConflict", "NativeIntakeSourcePolicyConflict"})
_SHA_PATTERN = re.compile(r"[0-9a-f]{7,64}")
_REF_PATTERN = re.compile(r"[0-9a-f]{64}")
_RUN_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
_STAGE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}\.[A-Za-z_][A-Za-z0-9_]{0,79}")
_SQLSTATE = re.compile(r"[0-9A-Z]{5}")
_CLASSNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,199}")
_TEST_NAME = re.compile(r"test_[A-Za-z0-9_]{1,199}(\[[A-Za-z0-9_., :=<>+-]{0,200}\])?")
_WAIT_CATEGORIES = frozenset({"Lock", "LWLock", "IO", "Client", "IPC", "Timeout", "Activity",
    "Extension", "BufferPin", "no_wait_observed", "unknown"})


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_none(value: object) -> bool:
    return value is None


def _text(pattern: re.Pattern):
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _one_of(*allowed):
    return lambda value: isinstance(value, str) and value in allowed


def _optional(schema):
    return ("optional", schema)


def _mapping(key_check, schema):
    return ("mapping", key_check, schema)


_sha, _ref, _identifier = _text(_SHA_PATTERN), _text(_REF_PATTERN), _text(_IDENTIFIER)
_count = _is_strict_int
_ERROR = {"class": _identifier, "sqlstate": _optional(_text(_SQLSTATE))}
_SQL_TOTALS = {"sql_count": _count, "incomplete_sql_count": _count, "deadline_sql_count": _count,
    "injected_ms": _is_finite_number, "execute_ms": _is_finite_number, "observer_ms": _is_finite_number}
_maybe_number = _optional(_is_finite_number)
_QUERY = {
    "id": _count, "connection": _count, "stage": _optional(_count), "category": _one_of("deadline", "other"),
    "start_ms": _is_finite_number, "injection_start_ms": _maybe_number, "injection_end_ms": _maybe_number,
    "injected_ms": _is_finite_number, "execute_start_ms": _maybe_number, "execute_end_ms": _maybe_number,
    "execute_ms": _maybe_number, "observer_ms": _maybe_number, "end_ms": _maybe_number,
    "error": _optional(_ERROR),
    "wait": {"status": _one_of("sampled_lock", "sampled_no_lock", "unknown"), "samples": _count,
        "known_samples": _count, "categories": _mapping(lambda k: k in _WAIT_CATEGORIES, _count),
        "unknown_samples": _count, "lock_wait_ms": _is_none},
}
_STAGE = {"id": _count, "name": _text(_STAGE_NAME), "parent": _optional(_count), "start_ms": _is_finite_number,
    "end_ms": _maybe_number, "root_remaining_start_ms": _maybe_number, "root_remaining_end_ms?": _maybe_number,
    "error": _optional(_ERROR), **_SQL_TOTALS}
_BUDGET = {"class": _identifier, "init_start_ms": _is_finite_number, "init_end_ms": _is_finite_number,
    "initial_monotonic_deadline_ms": _is_finite_number, "monotonic_deadline_ms": _is_finite_number,
    "sql_deadline_shortened_ms": _maybe_number, "initial_sql_deadline_past_root_ms": _maybe_number}
_OPERATION = {"id": _count, "kind": _one_of("parser_admit", "http"), "phase": _one_of("setup", "call", "teardown"),
    "parent": _optional(_count), "start_ms": _is_finite_number, "end_ms": _maybe_number, "queries": [_QUERY],
    "stages": [_STAGE], "error": _optional(_ERROR), "parser_enqueue_attempted": _is_bool,
    "parser_enqueue_completed": _is_bool, "root_remaining_end_ms?": _maybe_number, "budgets?": [_BUDGET],
    "http_status?": _count, **_SQL_TOTALS}
_PHASE_COUNTS = _mapping(
    lambda k: k in {f"{p}:{o}" for p in ("setup", "call", "teardown") for o in ("passed", "failed", "skipped")},
    _count)
RECEIPT_SCHEMAS = {
    "run": {"type": _one_of("run"), "run_id": _optional(_text(_RUN_ID_PATTERN))},
    "test": {"type": _one_of("test"), "node_ref": _ref,
        "settings": {"delay_ms": _is_finite_number, "sample_ms": _is_finite_number,
            "sampler": _one_of("live", "off", "fail")},
        "connections?": [{"connection": _count, "server_version_num": _optional(_count)}],
        "operations": [_OPERATION],
        "sampler": {"mode": _one_of("live", "off", "fail"), "attempts": _count, "query_ms": _is_finite_number,
            "errors": [_ERROR], "stopped": _is_bool}},
    "phase": {"type": _one_of("phase"), "node_ref": _ref, "phase": _one_of("setup", "call", "teardown"),
        "outcome": _one_of("passed", "failed", "skipped"), "duration_ms": _is_finite_number},
    "session": {"type": _one_of("session"), "exitstatus": _count, "phase_counts": _PHASE_COUNTS},
}
_flag = _one_of("True", "False")
_fault = _one_of("[]", '["audit"]', '["key_after_enqueue"]')
_ADMISSION_NUMBERS = {"duration_ms": _is_finite_number, "sql_count": _count,
    "deadline_sql_count": _count, "sql_ms": _is_finite_number}
PROPERTY_SCHEMA = {
    "parser_admission_fault_reached?": _fault, "parser_admission_fault_rollback_unchanged?": _flag,
    "baseline_fault_reached?": _fault, "baseline_raised_class?": _identifier,
    "baseline_raised_is_deadline?": _flag, "baseline_rollback_unchanged?": _flag,
    "parser_admission_lock_wait?": {"duration_ms": _is_finite_number, "sqlstate": _optional(_text(_SQLSTATE))},
    "parser_admission_new?": _ADMISSION_NUMBERS, "parser_admission_replay?": _ADMISSION_NUMBERS,
}
JSON_PROPERTIES = {"parser_admission_lock_wait", "parser_admission_new", "parser_admission_replay"}
_OUTCOMES = ("passed", "failure", "setup_error", "skipped")
_VARIANT_TREES = {"tree_submission": _sha, "tree_baseline": _sha, "tree_candidate": _sha}
META_SCHEMA = {"head": _sha, "baseline_sha": _sha, "candidate_sha": _sha, **_VARIANT_TREES,
    "probe_sha256": _ref, "tooling_test_sha256": _ref, "rollback_harness_sha256": _ref,
    "sample_ms": _is_finite_number, "preflight_pg_server_version_num?": _count,
    "pg_server_version_num?": _count,  # the preflight value under its name in older receipts
    "run_scope?": _one_of("full", "partial"), "selected_labels?": [_one_of(*SUMMARY_ORDER)]}
EXIT_SCHEMA = {
    "label": _one_of(*SUMMARY_ORDER), "head": _sha, "source": _sha, "source_tree": _sha,
    "source_verified_before": _is_bool, "source_verified_after": _is_bool,
    "probe_sha256": _ref, "tooling_test_sha256": _optional(_ref), "rollback_harness_sha256": _optional(_ref),
    "niceness": _count, "delay_ms": _is_finite_number, "sample_ms": _maybe_number,
    "sampler": _one_of("live", "off", "fail", "not_loaded"), "exit_code": _optional(_count),
    "timed_out?": _is_bool,  # written by the runner; a null exit code alone does not say why
    "elapsed_seconds": _is_finite_number, "waited_for_quiet_seconds": _is_finite_number,
    "host_cpu_busy_percent": _is_finite_number, "cpu_pressure_some_percent": _maybe_number,
    "load_before": [_is_finite_number], "load_after": [_is_finite_number],
    "node_refs": _mapping(_ref, _text(re.compile(r"[A-Za-z0-9_./]{1,200}\.py(::" + _TEST_NAME.pattern + r")?"))),
    "counts": _optional(_mapping(lambda k: k in _OUTCOMES, _count)),
    "cases": _optional([{"classname": _text(_CLASSNAME), "name": _text(_TEST_NAME), "outcome": _one_of(*_OUTCOMES),
        "elements?": [_one_of("setup_error", "teardown_error", "unknown_error", "failure", "skipped")],  # one per phase
        "error_phase?": _one_of("setup", "teardown", "unknown"), "error_class?": _identifier,
        "skip_category?": _one_of("database_unreachable", "other"), "properties": PROPERTY_SCHEMA}]),
    "collected_cases?": _optional([{"classname": _text(_CLASSNAME), "name": _text(_TEST_NAME)}]),
    "run_id?": _text(_RUN_ID_PATTERN), "receipt_sha256?": _optional(_ref),
    "pg_server_version_num?": _optional(_count),
    "receipt_rejected_fields": [_text(re.compile(r"[A-Za-z0-9_.<>\[\]]{1,120}"))],
}
ABORT_SCHEMA = {"label": _one_of(*SUMMARY_ORDER), "max_cpu_psi": _maybe_number, "wait_quiet_seconds": _is_finite_number,
    "cpu_pressure": _mapping(lambda k: k in {"avg10", "avg60", "avg300", "total"}, _is_finite_number),
    "loadavg": [_is_finite_number], "error_class": _identifier}
PREFLIGHT_SCHEMA = {"stage": _one_of("postgresql_connect", "postgresql_version"), "error_class": _optional(_identifier),
    "sqlstate": _optional(_text(_SQLSTATE)), "server_version_num": _optional(_count)}
FIXED_ARTIFACT_SCHEMAS = {"run-meta.json": META_SCHEMA, "host-pressure-abort.json": ABORT_SCHEMA,
    "preflight-failure.json": PREFLIGHT_SCHEMA}
SUMMARY_NAME = "deidentified-summary.json"


def _project(value: object, schema: object, rejected: list[str], path: str = ""):
    """Keep only what the closed schema allows; report rejected positions, never their content."""
    if isinstance(schema, tuple) and schema[0] == "optional":
        return None if value is None else _project(value, schema[1], rejected, path)
    if isinstance(schema, tuple):
        if not isinstance(value, dict):
            rejected.append(path or "<root>")
            return None
        clean = {}
        for key, item in value.items():
            if isinstance(key, str) and schema[1](key):
                clean[key] = _project(item, schema[2], rejected, path + ".<key>")
            else:
                rejected.append(path + ".<unexpected>")
        return clean
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            rejected.append(path or "<root>")
            return None
        names = {name.rstrip("?"): (item, name.endswith("?")) for name, item in schema.items()}
        if set(value) - set(names):
            rejected.append(path + ".<unexpected>")
        clean = {}
        for name, (item, may_be_absent) in names.items():
            if name in value:
                clean[name] = _project(value[name], item, rejected, f"{path}.{name}")
            elif not may_be_absent:
                rejected.append(f"{path}.{name}")
                clean[name] = None
        return clean
    if isinstance(schema, list):
        if not isinstance(value, list):
            rejected.append(path or "<root>")
            return None
        return [_project(item, schema[0], rejected, path + "[]") for item in value]
    if schema(value):
        return value
    rejected.append(path or "<root>")
    return None


def _project_receipt_row(row: object, rejected: list[str]) -> dict | None:
    kind = row.get("type") if isinstance(row, dict) else None
    schema = RECEIPT_SCHEMAS.get(kind) if isinstance(kind, str) else None
    if schema is None:
        rejected.append("<record>")
        return None
    return _project(row, schema, rejected, kind)


def _receipt_pg_versions(rows: list[dict]) -> list[int | None]:
    """Distinct versions reported by the connections which ran observed SQL; None is an unread one."""
    versions = set()
    for row in rows:
        if row["type"] == "test":
            reported = {c["connection"]: c["server_version_num"] for c in row.get("connections") or []}
            used = {query["connection"] for op in row["operations"] for query in op["queries"]}
            versions |= {reported.get(connection) for connection in used | set(reported)}
    return sorted(versions, key=lambda version: (version is None, version))


def _single_pg_version(versions: list[int | None]) -> int | None:
    return versions[0] if len(versions) == 1 else None


def _write_json(path: Path, value: object, schema: object) -> None:
    """The only writer of matrix JSON inputs: refuse, rather than persist, anything unlisted."""
    rejected: list[str] = []
    clean = _project(value, schema, rejected)
    if rejected:
        raise RuntimeError(f"Refusing to persist unlisted fields: {sorted(set(rejected))}")
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(clean, indent=2, allow_nan=False))


def _filter_allowlisted_properties(raw_props: dict) -> dict:
    parsed = {}
    for key, value in raw_props.items():
        if key in JSON_PROPERTIES and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                continue
        schema = PROPERTY_SCHEMA.get(f"{key}?")
        if isinstance(schema, dict) and isinstance(value, dict):
            value = {name: value[name] for name in schema if name in value}
        if schema is not None:
            rejected: list[str] = []
            clean = _project(value, schema, rejected)
            if not rejected:
                parsed[key] = clean
    return parsed


FORBIDDEN_SUMMARY_TOKENS = (
    "oday_native_parser_",
    "parser_engineering_database",
    "parser_normal_close_observations",
    "parser_normal_close_drain_seconds",
    '"oid"',
    '"pid"',
    "127.0.0.1",
    "localhost",
    "postgresql://",
    "postgres://",
    "/" "home" "/",
    "/" "tmp" "/",
    "unobserved_intervals",
    "secret",
)


def _scan_forbidden_tokens(output_dir: Path, sensitive: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Audit EVERY file: known names only, closed schema, no forbidden text."""
    receipts = {f"{label}.jsonl" for label in SUMMARY_ORDER}
    exits = {f"{label}-exit.json" for label in SUMMARY_ORDER}
    hits: list[dict[str, str]] = []
    for path in sorted(output_dir.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        name = path.relative_to(output_dir).as_posix()
        if name not in receipts | exits | {SUMMARY_NAME} | set(FIXED_ARTIFACT_SCHEMAS) or path.is_symlink():
            suffix = path.suffix if re.fullmatch(r"\.[a-z]{1,8}", path.suffix) else ""
            hits.append({"file": f"<unlisted{suffix}>", "token": "unlisted_artifact"})
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        hits.extend({"file": name, "token": token} for token in FORBIDDEN_SUMMARY_TOKENS if token in text)
        # Values known only to the running matrix are reported by category.
        hits.extend({"file": name, "token": category} for category, value in (sensitive or {}).items()
            if value and value in text)
        rejected: list[str] = []
        try:
            if name in receipts:
                for line in text.splitlines():
                    if line.strip():
                        _project_receipt_row(json.loads(line), rejected)
            elif name != SUMMARY_NAME:
                _project(json.loads(text), FIXED_ARTIFACT_SCHEMAS.get(name, EXIT_SCHEMA), rejected)
        except ValueError:
            rejected.append("<malformed>")
        hits.extend({"file": name, "token": "schema:" + item} for item in sorted(set(rejected)))
    return hits


def _error_class(message: str) -> str:
    """The exception class alone; pytest messages can contain values and connection errors."""
    message = re.sub(r'^failed on (setup|teardown) with "', "", message)
    if message.startswith("assert "):
        return "AssertionError"
    found = re.match(r"(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w{0,79})(?=:|$|\")", message, re.ASCII)
    return found[1] if found else "unclassified"


def _case_identity(classname: str, name: str) -> tuple[str, str]:
    """Unexpected identity stays distinguishable without persisting its text."""
    if _CLASSNAME.fullmatch(classname) and _TEST_NAME.fullmatch(name):
        return classname, name
    return "unlisted", "test_unlisted_" + _node_ref(classname + "::" + name)[:16]


# The element pytest writes for a phase which did not pass. A skip does not say which phase it was.
_PHASE_ELEMENTS = {("setup", "failed"): "setup_error", ("call", "failed"): "failure", ("teardown", "failed"): "teardown_error",
    **{(phase, "skipped"): "skipped" for phase in ("setup", "call", "teardown")}}


def _deciding_element(elements) -> tuple[str, ...]:
    """The one element, if any, which names the testcase's outcome: its first error, else a failure, else a skip."""
    return tuple([e for kind in ("error", "failure", "skipped") for e in elements if e.endswith(kind)][:1])


def _junit_outcome(elements) -> tuple[str, str | None]:
    """The outcome, where any error is a setup_error, and the phase of the first error."""
    for element in _deciding_element(elements):
        phase, error, _ = element.partition("_error")
        return ("setup_error", phase) if error else (element, None)
    return "passed", None


def _junit_testcases(seen: dict[str, str]) -> list[tuple[str, ...]]:
    """What pytest writes for one node with these phases: the elements of each testcase.

    One testcase, except that a failed call is closed before its failed teardown opens a second one.
    """
    elements = tuple(e for p in ("setup", "call", "teardown") if (e := _PHASE_ELEMENTS.get((p, seen.get(p)))))
    return [(e,) for e in elements] if elements == ("failure", "teardown_error") else [elements]


# Every way pytest can run one node: a call only after a passed setup, a teardown always.
_ENDS = ("passed", "failed", "skipped")
_EXECUTIONS = tuple({"setup": setup, "call": call, "teardown": teardown}
    for setup in _ENDS for call in (_ENDS if setup == "passed" else (None,)) for teardown in _ENDS)
_WRITTEN = tuple((seen, _junit_testcases(seen)) for seen in _EXECUTIONS)
_TESTCASES = {elements for _, testcases in _WRITTEN for elements in testcases}


def _same_elements(own, elements) -> bool:
    """An error phase which JUnit's message did not name contradicts nothing."""
    return len(own) == len(elements) and all(
        e == other or (e == "unknown_error" and other.endswith("_error")) for e, other in zip(own, elements, strict=True))


def _case_elements(case: dict) -> tuple[str, ...] | None:
    """Every element of a testcase; of an older receipt only the one which decided its outcome.

    None if the testcase proves nothing: part of it was unreadable, its own fields disagree, or pytest
    writes no such testcase. An unreadable element is never dropped, which would leave a passed testcase.
    """
    outcome, older = case["outcome"], "elements" not in case
    phase = case.get("error_phase", UNKNOWN if older and outcome == "setup_error" else None)
    elements = case.get("elements")
    if older:
        elements = [] if outcome == "passed" else [f"{phase}_error" if outcome == "setup_error" else outcome]
    if elements is None or None in elements or _junit_outcome(elements) != (outcome, phase):
        return None
    if (case.get("error_class") is not None and outcome in ("passed", "skipped")) \
            or (case.get("skip_category") is not None and outcome != "skipped"):
        return None
    return tuple(elements) if any(_same_elements(elements, written) for written in _TESTCASES) else None


def _are_testcases(written: list[dict], expected: list[tuple[str, ...]]) -> bool:
    def same(case, elements):
        own = _case_elements(case)
        return own is not None and _same_elements(own, elements if "elements" in case else _deciding_element(elements))

    return len(written) == len(expected) and all(map(same, written, expected))


def _junit_executions(written: list[dict], whole: bool = False) -> list[dict]:
    """The executions of ONE node which write these testcases: none for a missing, repeated or contradictory result.

    Of a failed call with a failed teardown either testcase may be missing. So a teardown error alone never says how
    the call ended, and a failure alone says how the teardown did only if JUnit is known to be `whole`.
    """
    def fits(testcases):
        kept = [testcases, *([one] for one in testcases)]
        if whole and written[0]["outcome"] == "failure":
            kept = kept[:1]
        return any(_are_testcases(written, some) for some in kept)

    return [seen for seen, testcases in _WRITTEN if written and fits(testcases)]


def _phase_executions(seen) -> list[dict]:
    """The executions in which the (phase, outcome) pairs the timing file has ended like this.

    All of them without any pair, and none if the pairs cannot be one execution's.
    """
    return [e for e in _EXECUTIONS if all(e[phase] == outcome for phase, outcome in seen)]


def _outcomes_of(testcases) -> tuple[str, ...]:
    return tuple(_junit_outcome(elements)[0] for elements in testcases)


def _added_to_totals(execution: dict, written: list[dict] | None) -> set[tuple[str, ...]]:
    """What a node which ran like this can have added to JUnit's totals: its testcases, or those JUnit still has.

    The totals may be older or newer than the loss of a testcase. None: JUnit does not say which are left.
    """
    whole = _outcomes_of(_junit_testcases(execution))
    left = {(), *((one,) for one in whole)} if written is None else {tuple(case["outcome"] for case in written)}
    return {whole, *left}


# What one node adds to the group: its testcases' outcomes, a call which ran, a failed setup and a failed teardown.
_SUMS = (*_OUTCOMES, "calls", "setup", "teardown")
_ADDS = tuple((*(_outcomes_of(testcases).count(k) for k in _OUTCOMES), int(seen["call"] in ("passed", "failed")),
    int(seen["setup"] == "failed"), int(seen["teardown"] == "failed")) for seen, testcases in _WRITTEN)


def _solve(executions: dict[str, list[dict]], counts: dict[str, int] | None, written: dict[str, list[dict]] | None,
        exit_code: int | None) -> tuple[dict[str, list[dict]], dict[str, int | str]] | None:
    """All ways in which the nodes can have run TOGETHER, or None if there is none.

    One execution per node, whose testcases add up to JUnit's totals (None: no totals), and of which exit 0 lets none
    fail and exit 1 needs one which did; any other exit says nothing. Returns each node's executions which have a part
    in some solution, and the sums which every solution shares: a sum can be certain where no single node is.
    Choices which leave the same totals are one state with the least and the most of each sum, never multiplied out.
    """
    keys, goal = tuple(counts or ()), tuple((counts or {}).values())
    nodes: dict[str, frozenset] = {}
    for ref, own in executions.items():
        left = None if written is None else written.get(ref, [])
        nodes[ref] = frozenset((_EXECUTIONS.index(seen), tuple(outcomes.count(k) for k in keys)) for seen in own
            if exit_code != 0 or "failed" not in seen.values() for outcomes in _added_to_totals(seen, left))

    sums = dict.fromkeys(_SUMS, UNKNOWN)
    if not nodes:
        return None if any(goal) else ({}, sums)

    def merged(states, key, low, high):
        known = states.get(key)
        states[key] = (low, high) if known is None else (
            tuple(map(min, known[0], low)), tuple(map(max, known[1], high)))

    @functools.cache
    def choices(node):
        found: dict = {}
        for index, taken in node:
            merged(found, (taken, "failed" in _EXECUTIONS[index].values()), _ADDS[index], _ADDS[index])
        return found

    def added(states, node, room):
        after: dict = {}
        for (left, failed), (low, high) in states.items():
            for (taken, fails), (least, most) in choices(node).items():
                rest = tuple(n - t for n, t in zip(left, taken, strict=True))
                if all(0 <= n <= most_left for n, most_left in zip(rest, room, strict=True)):
                    merged(after, (rest, failed or fails), tuple(map(sum, zip(low, least, strict=True))),
                        tuple(map(sum, zip(high, most, strict=True))))
        return after

    @functools.cache  # most nodes of a large group are alike
    def without(node):
        """The states which all the other nodes leave for this one."""
        others = list(nodes.values())
        others.remove(node)
        rooms = [(0,) * len(keys)]  # the most which the nodes still to come can take
        for other in (node, *reversed(others)):
            rooms.append(tuple(n + max((taken[i] for _, taken in other), default=0) for i, n in enumerate(rooms[-1])))
        states = {(goal, False): ((0,) * len(_SUMS),) * 2}
        for other, room in zip(others, reversed(rooms[1:-1]), strict=True):
            states = added(states, other, room)
        return states

    def part(index, taken, node):
        fails = "failed" in _EXECUTIONS[index].values()
        return any((taken, failed) in without(node) for failed in ((False, True) if fails or exit_code != 1 else (True,)))

    fitting = {ref: [_EXECUTIONS[i] for i in sorted({i for i, taken in node if part(i, taken, node)})] for ref, node in nodes.items()}
    if not all(fitting.values()):
        return None
    node = next(iter(nodes.values()))
    ends = [bounds for (_, failed), bounds in added(without(node), node, (0,) * len(keys)).items() if failed or exit_code != 1]
    for i, name in enumerate(_SUMS):
        least, most = min(low[i] for low, _ in ends), max(high[i] for _, high in ends)
        sums[name] = least if least == most else UNKNOWN
    return fitting, sums


def _agreed(executions: list[dict], answer):
    """What every execution left by the evidence says. Without one, or where they differ, nothing is proven."""
    answers = {answer(seen) for seen in executions}
    return answers.pop() if len(answers) == 1 else UNKNOWN


def _call_end(executions: list[dict]) -> str:
    """The only judge of a call, with and without the probe, for the totals, the nodes and the controls."""
    return _agreed(executions, lambda seen: seen["call"] or "not_called")


def _node_case(written: list[dict]) -> dict | None:
    """One node's own result, or None if pytest cannot have written these for one execution of it.

    Of two testcases the first is the call's; the second also has what the teardown recorded.
    """
    if not _junit_executions(written):
        return None
    return {**written[0], "properties": {k: v for c in written for k, v in (c["properties"] or {}).items()}}


def _parse_junit(raw: bytes) -> tuple[list[dict], dict[str, int], dict[str, str]] | None:
    """Reduce in-memory JUnit to allow-listed cases; also return values the audit must not find."""
    try:
        tree = ET.fromstring(raw)
    except ET.ParseError:
        return None
    cases, sensitive = [], {}
    for item in tree.iter("testcase"):
        props = {p.attrib["name"]: p.attrib.get("value") for p in item.findall("./properties/property")}
        try:
            database = json.loads(props.get("parser_engineering_database") or "{}").get("name")
        except (ValueError, AttributeError):
            database = None
        if database:
            sensitive[f"engineering_database_{len(sensitive)}"] = database
        classname, name = _case_identity(item.attrib.get("classname") or "", item.attrib.get("name") or "")
        elements, messages = [], []
        for child in item:
            if child.tag in ("error", "failure", "skipped"):
                messages.append(child.attrib.get("message") or "")
                phase = re.match(r"failed on (setup|teardown) with", messages[-1])
                elements.append(child.tag if child.tag != "error" else f"{phase[1] if phase else UNKNOWN}_error")
        outcome, error_phase = _junit_outcome(elements)
        case = {"classname": classname, "name": name, "outcome": outcome, "elements": elements,
            "properties": _filter_allowlisted_properties(props)}
        message = next((messages[elements.index(e)] for e in _deciding_element(elements)), "")
        if outcome == "skipped":
            case["skip_category"] = "database_unreachable" if "unreachable" in message else "other"
        elif elements:
            case["error_class"] = _error_class(message)
        if error_phase:
            case["error_phase"] = error_phase
        cases.append(case)
    return cases, {k: sum(c["outcome"] == k for c in cases) for k in _OUTCOMES}, sensitive


# --- Executed sources -------------------------------------------------------


def _read_cpu_ticks() -> tuple[int, int]:
    values = [int(x) for x in Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:9]]
    return sum(values), values[3] + values[4]


def _cpu_busy_percent(before: tuple[int, int], after: tuple[int, int]) -> float:
    return round(100 * (1 - (after[1] - before[1]) / max(1, after[0] - before[0])), 1)


def _cpu_pressure() -> dict[str, float]:
    psi = Path("/proc/pressure/cpu")
    if not psi.is_file():
        return {}
    fields = psi.read_text(encoding="utf-8").splitlines()[0].split()[1:]
    return {key: float(value) for key, value in (field.split("=", 1) for field in fields)}


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}}


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], env=_git_environment(), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True).stdout


class MatrixSource:
    """One fresh checkout of a fixed commit whose every file is compared with its Git object."""

    def __init__(self, repo: Path, sha: str, dest: Path, overlay: dict[str, bytes]):
        self.sha, self.root = sha, dest
        self.tree = _git(repo, "rev-parse", sha + "^{tree}").decode().strip()
        self.objects = {}
        for entry in _git(repo, "ls-tree", "-r", "-z", self.tree).split(b"\0"):
            if entry:
                details, path = entry.split(b"\t", 1)
                mode, kind, oid = details.decode().split()
                if kind != "blob" or not mode.startswith("100"):
                    raise RuntimeError(f"Unsupported object in matrix source {sha}")
                self.objects[os.fsdecode(path)] = oid
        self.signatures: dict[str, tuple] = {}
        dest.mkdir(parents=True)
        archive = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", sha],
            env=_git_environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert archive.stdout is not None
        try:
            subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
        finally:
            archive.stdout.close()
            status = archive.wait()
        if status != 0:
            raise RuntimeError(f"git archive failed for {sha} with exit code {status}")
        for path, content in overlay.items():
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_bytes(content)
            self.objects[path] = self._object_id(content)
        if self.differences():
            raise RuntimeError(f"Extracted source does not match commit {sha}")

    def _object_id(self, content: bytes) -> str:
        algorithm = hashlib.sha256 if len(self.tree) == 64 else hashlib.sha1
        return algorithm(b"blob %d\0" % len(content) + content).hexdigest()

    def differences(self) -> list[str]:
        """Missing, extra or altered files. Unchanged inode/size/mtime/ctime needs no second hash."""
        found, different = set(), []
        for directory, folders, files in os.walk(self.root):
            for name in [*files, *(f for f in folders if (Path(directory) / f).is_symlink())]:
                path = Path(directory) / name
                relative = path.relative_to(self.root).as_posix()
                found.add(relative)
                state = path.lstat()
                signature = (state.st_mode, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns)
                if relative in self.objects and self.signatures.get(relative) == signature:
                    continue
                if (relative not in self.objects or not stat.S_ISREG(state.st_mode)
                        or self._object_id(path.read_bytes()) != self.objects[relative]):
                    different.append(relative)
                else:
                    self.signatures[relative] = signature
        return sorted({*different, *(set(self.objects) - found)})


def prepare_matrix_archives(repo: Path, archive_root: Path) -> dict:
    """Create all executed sources from fixed commits; never reuse or repair a directory."""
    if archive_root.exists() or archive_root.is_symlink():
        raise SystemExit("Refusing to reuse existing archive directory: its content cannot be verified")
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    committed = {path: _git(repo, "show", f"{head}:{path}") for path in (PROBE_PATH, TOOLING_TARGET_NODE)}
    running = {PROBE_PATH: inspect.getsourcefile(TimingProbe), TOOLING_TARGET_NODE: __file__}
    for path, content in committed.items():
        if (repo / path).read_bytes() != content or Path(running[path]).read_bytes() != content:
            raise SystemExit(f"Refusing an uncommitted or different matrix tool: {path}")
    probe = {PROBE_PATH: committed[PROBE_PATH]}
    sources = {variant: MatrixSource(repo, sha, archive_root / variant, overlay) for variant, sha, overlay in (
        ("submission", head, {}), ("baseline", BASELINE_SHA, probe), ("candidate", CANDIDATE_SHA, probe))}
    harness = archive_root / ROLLBACK_HARNESS_NAME
    harness.write_text(BASELINE_4MS_ROLLBACK_HARNESS, encoding="utf-8")
    return {
        "head": head,
        "sources": sources,
        "probe_sha256": hashlib.sha256(committed[PROBE_PATH]).hexdigest(),
        "tooling_test_sha256": hashlib.sha256(committed[TOOLING_TARGET_NODE]).hexdigest(),
        "rollback_harness_sha256": hashlib.sha256(BASELINE_4MS_ROLLBACK_HARNESS.encode()).hexdigest(),
    }


def _matrix_environment(root: Path, dsn: str) -> dict[str, str]:
    """The same settings for every group; ambient pytest/Python options cannot alter one."""
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PYTHON")) and k != "PGOPTIONS"}
    return {**inherited, "INTAKE_TEST_DATABASE_URL": dsn, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}


def _verify_import_origins(python: str, source: MatrixSource, dsn: str) -> None:
    """An installed copy of the product must not stand in for the extracted commit."""
    code = ("import importlib.util,json,sys;"
        "print(json.dumps([getattr(importlib.util.find_spec(n),'origin',None) for n in sys.argv[1:]]))")
    result = subprocess.run([python, "-c", code, *IMPORT_ORIGIN_MODULES], cwd=source.root,
        env=_matrix_environment(source.root, dsn), capture_output=True, text=True, timeout=120)
    origins = json.loads(result.stdout) if result.returncode == 0 else [None]
    if not all(origin and Path(origin).is_relative_to(source.root) for origin in origins):
        raise SystemExit(f"Matrix source {source.sha} is not what the interpreter would import")


def _postgresql_preflight(python: str, root: Path, dsn: str) -> dict:
    """Server version or a classified failure; the DSN and driver message are never printed."""
    code = ("import json,os,psycopg\n"
        "try:\n"
        "    c=psycopg.connect(os.environ['INTAKE_TEST_DATABASE_URL'],connect_timeout=5)\n"
        "    print(json.dumps({'server_version_num':int(c.execute('SHOW server_version_num').fetchone()[0])}))\n"
        "except Exception as e:\n"
        "    print(json.dumps({'error_class':type(e).__name__,'sqlstate':getattr(e,'sqlstate',None)}))\n")
    result = subprocess.run([python, "-c", code], cwd=root, env=_matrix_environment(root, dsn),
        capture_output=True, text=True, timeout=120)
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {"error_class": "PreflightProcessFailed", "sqlstate": None}


def _collect_tooling_cases(python: str, root: Path, dsn: str) -> list[dict[str, str]] | None:
    """What the tooling file itself defines, asked of pytest separately from the run; None if unknown."""
    code = ("import json,sys,pytest\n"
        "class Collected:\n"
        "    def pytest_collection_finish(self, session):\n"
        "        with open(sys.argv[1],'w',encoding='utf-8') as stream:\n"
        "            json.dump([item.nodeid for item in session.items],stream)\n"
        "raise SystemExit(pytest.main(['--collect-only','-q','-p','no:cacheprovider',sys.argv[2]],"
        "plugins=[Collected()]))\n")
    with tempfile.TemporaryDirectory(prefix="parser-timing-") as private:
        listing = Path(private) / "collected.json"
        try:
            result = subprocess.run([python, "-c", code, str(listing), TOOLING_TARGET_NODE], cwd=root,
                env=_matrix_environment(root, dsn), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=300)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode != 0 or not listing.exists():
            return None
        nodeids = json.loads(listing.read_text(encoding="utf-8"))
    collected = []
    for nodeid in nodeids:
        # A parameter id may itself contain "::", so split only the part before it.
        path, bracket, params = nodeid.partition("[")
        classname, name = _case_identity(_expected_junit_classname(path), path.split("::", 1)[-1] + bracket + params)
        collected.append({"classname": classname, "name": name})
    return collected


# --- Measurement evidence ---------------------------------------------------


def _close(left: float, right: float, tolerance: float = 0.01) -> bool:
    return abs(left - right) <= tolerance


def _root_set_the_sql_deadline(op: dict) -> bool:
    """No budget's SQL deadline was moved off its root; an earlier source approval does that (None: not recorded)."""
    moved = [budget["sql_deadline_shortened_ms"] for budget in op.get("budgets") or []]
    return bool(moved) and all(by is not None and abs(by) < 0.001 for by in moved)


def _expiry(op: dict, *, root_conflict_received: bool | None = None) -> dict:
    """Whether this operation's own evidence proves that the 750ms root ended it.

    cause is root_deadline, unknown, or None if nothing which can look like a deadline ended it.
    The only direct evidence is a test which compared the message of the conflict it received
    (root_conflict_received), and only if no earlier SQL deadline was in force. A cancelled SQL
    never proves it: 55P03 or 57014 does not say what cancelled it, and the time at which
    Cursor.execute returned is the client's, not the server's. A cancellation before the root can
    return after it. The timeout in force is not recorded either, so the cause stays unknown.
    """
    cancelled = [e["sqlstate"] for e in (*(q["error"] for q in op["queries"]), op["error"], *(s["error"] for s in op["stages"]))
        if e and e["sqlstate"] in DEADLINE_SQLSTATES]
    found = {"cause": None, "evidence": None, "sqlstate": cancelled[0] if cancelled else None}
    raised = op["error"]["class"] if op["error"] else None
    if op["end_ms"] is None:
        return {**found, "cause": UNKNOWN}
    if raised is None and (op.get("http_status") or 0) < 400:
        return found  # it succeeded, however late
    # An earlier source approval raises the same message.
    if root_conflict_received and raised == "NativeParserConflict" and _root_set_the_sql_deadline(op):
        return {**found, "cause": "root_deadline", "evidence": "root_conflict_received_by_test"}
    refused = cancelled or op.get("http_status") == 409 or raised in REFUSAL_CLASSES
    if not refused or (root_conflict_received is False and not cancelled):
        return found
    return {**found, "cause": UNKNOWN}


def _sql_clock_holds(op: dict, query: dict) -> bool:
    """Whether the times which were recorded are in the order in which the probe reads its one clock."""
    times = [at for at in (op["start_ms"], *(query[key] for key in ("start_ms", "injection_start_ms", "injection_end_ms",
        "execute_start_ms", "execute_end_ms", "end_ms"))) if at is not None]
    return times == sorted(times) and (None in (query["execute_start_ms"], query["execute_end_ms"], query["execute_ms"])
        or _close(query["execute_ms"], query["execute_end_ms"] - query["execute_start_ms"]))


def _audit_operation(op: dict, delay_ms: float, audit: dict) -> list[str]:
    """Return missing/inconsistent measurements; count deadline violations separately."""
    problems: list[str] = []

    def need(condition, reason):
        if not condition and reason not in problems:
            problems.append(reason)

    if op["end_ms"] is None:
        return ["unfinished_operation"]
    queries, stages = op["queries"], {s["id"]: s for s in op["stages"]}
    complete = [q for q in queries if None not in (
        q["execute_start_ms"], q["execute_end_ms"], q["execute_ms"], q["observer_ms"], q["end_ms"])]
    need(complete, "no_sql")
    need(any(q["category"] == "deadline" for q in complete), "no_deadline_sql")
    need(len(complete) == len(queries) and op["incomplete_sql_count"] == 0, "incomplete_sql")

    def lineage(stage_id):
        chain = set()
        while stage_id is not None and stage_id in stages and stage_id not in chain:
            chain.add(stage_id)
            stage_id = stages[stage_id]["parent"]
        return chain

    owners = {id(q): lineage(q["stage"]) for q in complete}
    for target in (op, *op["stages"]):
        own = complete if target is op else [q for q in complete if target["id"] in owners[id(q)]]
        need(target["sql_count"] == len(own)
            and target["deadline_sql_count"] == sum(q["category"] == "deadline" for q in own)
            and all(_close(target[f], sum(q[f] for q in own)) for f in ("injected_ms", "execute_ms", "observer_ms")),
            "sql_totals_mismatch")
    for query in complete:
        need(query["stage"] is None or query["stage"] in stages, "unknown_sql_stage")
        need(_sql_clock_holds(op, query), "sql_clock_mismatch")
        injected = query["injection_start_ms"] is not None and query["injection_end_ms"] is not None
        need(injected and query["injected_ms"] >= delay_ms - 0.001 if delay_ms
            else not injected and query["injected_ms"] == 0, "injection_mismatch")
    for stage in op["stages"]:
        need(stage["end_ms"] is not None, "unfinished_stage")

    budgets = op.get("budgets") or []
    need(budgets and budgets[0]["class"] == BUDGET_CLASS_BY_KIND[op["kind"]], "missing_root_budget")
    for budget in budgets:
        initial = budget["initial_monotonic_deadline_ms"]
        extended = budget["monotonic_deadline_ms"] - initial
        if (abs(extended) > 0.001 or initial - budget["init_start_ms"] < 749.999
                or initial - budget["init_end_ms"] > 750.001):
            audit["budget_violations"] += 1
        shortened, past_root = budget["sql_deadline_shortened_ms"], budget["initial_sql_deadline_past_root_ms"]
        if shortened is None or past_root is None:
            need(False, "missing_sql_deadline")
        elif shortened < -0.001 or past_root > 2.0:
            audit["sql_deadline_violations"] += 1
    if budgets:
        deadline = budgets[0]["monotonic_deadline_ms"]
        need(op.get("root_remaining_end_ms") is not None, "missing_root_remaining")
        for item in (op, *op["stages"]):
            for edge in ("start", "end"):
                remaining = item.get(f"root_remaining_{edge}_ms")
                if remaining is not None and item[f"{edge}_ms"] is not None \
                        and not _close(item[f"{edge}_ms"] + remaining, deadline):
                    audit["boundary_violations"] += 1
    return problems


def _wait_supported(op: dict, query: dict, sampler: dict) -> bool:
    """Whether the probe can have written this wait, by this SQL alone: its samples are all accounted for.

    Each was taken inside this SQL's execute interval, so that has to be one. Only a live sampler which was stopped knows
    any, and it lists only categories it saw; "unknown" is none of these, so the samples it stands for are not known ones.
    """
    wait, seen = query["wait"], query["wait"]["categories"]
    samples, known, unknown = wait["samples"], wait["known_samples"], wait["unknown_samples"]
    return min(samples, known, unknown) >= 0 and known + unknown == samples \
        and UNKNOWN not in seen and all(n > 0 for n in seen.values()) and sum(seen.values()) == known \
        and not (samples and (None in (query["execute_start_ms"], query["execute_end_ms"]) or not _sql_clock_holds(op, query))) \
        and not (known and (sampler["mode"] != "live" or sampler["stopped"] is not True)) \
        and wait["status"] == ("sampled_lock" if "Lock" in seen else "sampled_no_lock" if 0 < known == samples else UNKNOWN)


def _subtract_intervals(span: tuple[float, float], peers: list[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    """Closed sub-intervals of span not intersecting any peer execute interval on the same connection."""
    pieces = [span]
    for o_start, o_end in peers:
        kept: list[tuple[float, float]] = []
        for lo, hi in pieces:
            if o_end < lo or o_start > hi:
                kept.append((lo, hi))
                continue
            if lo < o_start:
                left_hi = math.nextafter(o_start, -math.inf)
                if lo <= left_hi:
                    kept.append((lo, left_hi))
            if o_end < hi:
                right_lo = math.nextafter(o_end, math.inf)
                if right_lo <= hi:
                    kept.append((right_lo, hi))
        pieces = kept
        if not pieces:
            break
    return tuple(pieces)


def _regions_disjoint(left: tuple[tuple[float, float], ...], right: tuple[tuple[float, float], ...]) -> bool:
    return all(b < c or d < a for a, b in left for c, d in right)


def _point_in_region(point: float, region: tuple[tuple[float, float], ...]) -> bool:
    return any(lo <= point <= hi for lo, hi in region)


def _greedy_single_intervals(
    demands: list[tuple[tuple[tuple[float, float], ...], int]],
    limit: int | None = None,
) -> int:
    """Exact minimum attempts to satisfy single-piece interval demands (weighted interval stabbing)."""
    ordered = sorted(((region[0][0], region[0][1], count) for region, count in demands), key=lambda item: item[1])
    placed: list[tuple[float, int]] = []
    total = 0
    for lo, hi, need in ordered:
        covered = sum(count for point, count in placed if point >= lo)
        if covered < need:
            add = need - covered
            total += add
            if limit is not None and total > limit:
                return limit + 1
            placed.append((hi, add))
    return total


def _maximal_masks(masks: list[int]) -> list[int]:
    unique = sorted({m for m in masks if m}, key=lambda m: m.bit_count(), reverse=True)
    kept: list[int] = []
    for mask in unique:
        if not any((mask & existing) == mask for existing in kept):
            kept.append(mask)
    return kept


def _solve_component(
    comp: list[tuple[tuple[tuple[float, float], ...], int]],
    limit: int | None,
) -> int:
    if len(comp) == 1:
        need = comp[0][1]
        return need if limit is None or need <= limit else limit + 1
    if limit is not None and limit <= 0:
        return limit + 1
    if all(len(region) == 1 for region, _ in comp):
        return _greedy_single_intervals(comp, limit)
    points = sorted({lo for region, _ in comp for lo, _ in region})
    masks = _maximal_masks([
        sum(1 << i for i, (region, _) in enumerate(comp) if _point_in_region(point, region))
        for point in points
    ])
    initial_best = limit + 1 if limit is not None else sum(need for _, need in comp) + 1

    def greedy_upper(active_rem: list[int], active_masks: list[int], current_best: int) -> int:
        rem = list(active_rem)
        used = 0
        while True:
            alive = [i for i, v in enumerate(rem) if v > 0]
            if not alive:
                return used
            best_mask = 0
            best_cover = 0
            for m in active_masks:
                cover = sum(1 for i in alive if (m >> i) & 1)
                if cover > best_cover:
                    best_cover = cover
                    best_mask = m
            if best_cover == 0:
                return current_best
            min_need = min(rem[i] for i in alive if (best_mask >> i) & 1)
            step = max(1, min_need // 2)
            used += step
            if used >= current_best:
                return current_best
            for i in alive:
                if (best_mask >> i) & 1:
                    rem[i] -= step

    def solve(rem: tuple[int, ...], active_masks: tuple[int, ...], used: int, best: int) -> int:
        cur = list(rem)
        cur_masks = list(active_masks)
        while True:
            if used >= best:
                return best
            alive = [i for i, v in enumerate(cur) if v > 0]
            if not alive:
                return used
            # Project onto alive demands and drop dominated masks.
            alive_mask = sum(1 << i for i in alive)
            cur_masks = _maximal_masks([m & alive_mask for m in cur_masks])
            if not cur_masks:
                return best
            forced = False
            for i in alive:
                covering = [m for m in cur_masks if (m >> i) & 1]
                if not covering:
                    return best
                if len(covering) == 1:
                    mask = covering[0]
                    take = cur[i]
                    used += take
                    if used >= best:
                        return best
                    for j in alive:
                        if (mask >> j) & 1:
                            cur[j] -= take
                    forced = True
                    break
            if not forced:
                break
        if all(len(comp[i][0]) == 1 for i in alive):
            extra = _greedy_single_intervals([(comp[i][0], cur[i]) for i in alive], best - used - 1)
            return min(best, used + extra)
        lb_max = max(cur[i] for i in alive)
        max_deg = max(m.bit_count() for m in cur_masks)
        lb_deg = math.ceil(sum(cur[i] for i in alive) / max_deg)
        single = [(comp[i][0], cur[i]) for i in alive if len(comp[i][0]) == 1]
        lb_single = _greedy_single_intervals(single) if single else 0
        lb = max(lb_max, lb_deg, lb_single)
        if used + lb >= best:
            return best
        ub = used + greedy_upper(cur, cur_masks, best - used)
        if ub < best:
            best = ub
        if used + lb >= best:
            return best
        multi = [i for i in alive if len(comp[i][0]) > 1]
        branch_i = min(multi, key=lambda i: sum(1 for m in cur_masks if (m >> i) & 1))
        covering = [m for m in cur_masks if (m >> branch_i) & 1]
        pick = max(covering, key=lambda m: (m.bit_count(), sum(cur[j] for j in alive if (m >> j) & 1)))
        after_inc = tuple(v - 1 if (pick >> j) & 1 else v for j, v in enumerate(cur))
        best = solve(after_inc, tuple(cur_masks), used + 1, best)
        if used + lb >= best:
            return best
        without_pick = tuple(m for m in cur_masks if m != pick)
        return solve(tuple(cur), without_pick, used, best)

    opt = solve(tuple(need for _, need in comp), tuple(masks), 0, initial_best)
    return min(opt, limit + 1) if limit is not None else opt


def _min_attempts(
    demands: list[tuple[tuple[tuple[float, float], ...], int]],
    limit: int | None = None,
) -> int:
    """Minimum sampler attempts needed to satisfy all (region, count) demands simultaneously."""
    active = [(region, count) for region, count in demands if count > 0]
    if not active:
        return 0
    # Connected components via sweep-line over all interval pieces.
    parent = list(range(len(active)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    pieces = sorted((lo, hi, idx) for idx, (region, _) in enumerate(active) for lo, hi in region)
    cur_idx = pieces[0][2]
    max_hi = pieces[0][1]
    for lo, hi, idx in pieces[1:]:
        if lo <= max_hi:
            union(cur_idx, idx)
            if hi > max_hi:
                max_hi = hi
        else:
            cur_idx = idx
            max_hi = hi
    groups: dict[int, list[tuple[tuple[tuple[float, float], ...], int]]] = {}
    for idx, demand in enumerate(active):
        groups.setdefault(find(idx), []).append(demand)
    total = 0
    for comp in groups.values():
        rem_limit = None if limit is None else limit - total
        total += _solve_component(comp, rem_limit)
        if limit is not None and total > limit:
            return limit + 1
    return total


def _read_waits(record: dict) -> dict[int, str | None]:
    """The only reader of waits, for the nodes, the operations and the controls: each SQL's status by id(query).

    None if the probe cannot have written it, by the SQL's own fields or beside the test's other ones: one attempt is one
    interval of one sampler, so known and total sample demands must be jointly satisfiable across the full attributable
    sub-intervals on each connection.
    """
    sampler, own = record["sampler"], [(op, query) for op in record["operations"] for query in op["queries"]]
    waits = {id(query): query["wait"]["status"] if _wait_supported(op, query, sampler) else None for op, query in own}
    sampled = [query for _, query in own if waits[id(query)] and query["wait"]["samples"]]
    ran = [(query, (query["execute_start_ms"], math.inf if query["execute_end_ms"] is None else query["execute_end_ms"]))
        for _, query in own
        if query["execute_start_ms"] is not None
        and (query["execute_end_ms"] is None or query["execute_start_ms"] <= query["execute_end_ms"])]
    attempts = sampler["attempts"]
    refused: set[int] = set()
    demands_by_q: dict[int, list[tuple[tuple[tuple[float, float], ...], int]]] = {}
    for query in sampled:
        qid = id(query)
        wait = query["wait"]
        samples, known, unknown = wait["samples"], wait["known_samples"], wait["unknown_samples"]
        full = ((query["execute_start_ms"], query["execute_end_ms"]),)
        alone = _subtract_intervals(full[0], [span for other, span in ran if other is not query
            and other["connection"] == query["connection"]]) if known else ()
        if samples > attempts or (known and not alone):
            refused.add(qid)
            continue
        demands: list[tuple[tuple[tuple[float, float], ...], int]] = []
        if known > 0:
            demands.append((alone, known))
        if unknown > 0:
            demands.append((full, samples))
        demands_by_q[qid] = demands

    def demands_of(qids) -> list[tuple[tuple[tuple[float, float], ...], int]]:
        return [demand for qid in qids for demand in demands_by_q[qid]]

    active = list(demands_by_q)
    base = _min_attempts(demands_of(active))
    if base <= attempts:
        return {**waits, **dict.fromkeys(refused)}

    # Stage A (disjoint peer incompatibility) and initial sensitivity are both evaluated on active
    # so neither breaks symmetry before the other (e.g. triangle + disjoint single query).
    disjoint_refused: set[int] = set()
    for qid in active:
        for region, count in demands_by_q[qid]:
            disjoint = [
                other_demand
                for other_id in active if other_id != qid
                for other_demand in demands_by_q[other_id]
                if _regions_disjoint(region, other_demand[0])
            ]
            if count + _min_attempts(disjoint, limit=attempts - count) > attempts:
                disjoint_refused.add(qid)
                break
    sensitive = {
        qid for qid in active
        if _min_attempts(demands_of([other for other in active if other != qid]), limit=base - 1) < base
    }
    refused |= disjoint_refused | sensitive

    # Stage B: remaining joint infeasibility (e.g. cyclic multi-piece conflicts).
    while True:
        remaining = [qid for qid in active if qid not in refused]
        base = _min_attempts(demands_of(remaining))
        if base <= attempts:
            break
        drop = {
            qid for qid in remaining
            if _min_attempts(demands_of([other for other in remaining if other != qid]), limit=base - 1) < base
        }
        if not drop:
            cand_points = {lo for qid in remaining for region, _ in demands_by_q[qid] for lo, _ in region}
            universal = {
                qid for qid in remaining
                if all(count == 1 and all(_point_in_region(pt, region) for pt in cand_points)
                       for region, count in demands_by_q[qid])
            }
            drop = set(remaining) - universal if universal else set(remaining)
        refused |= drop

    return {**waits, **dict.fromkeys(refused)}


def _wait_problems(op: dict, expected: str, sampler: dict, waits: dict[int, str | None]) -> list[str]:
    """Unknown stays unknown: a status must follow from its own retained samples."""
    problems = set()
    for query in op["queries"]:
        wait = query["wait"]
        if waits[id(query)] is None:
            problems.add("wait_not_supported_by_samples")
        if (expected != "live" or sampler["stopped"] is not True) and (wait["known_samples"] or wait["status"] != "unknown"):
            problems.add("unknown_wait_promoted")
        if expected == "off" and wait["samples"]:
            problems.add("sampler_off_activity")
    return sorted(problems)


def _assess_control(
    control: str,
    node: dict,
    ops: list[dict],
    sampler: dict | None,
    statuses: dict[int, str | None],
    *,
    exit_code: int | None = None,
) -> list[str]:
    """Reasons why a control was NOT established; empty means its own evidence is present.

    lock_wait is the wait and the rollback. What cancelled the waiting SQL is a question of its own: see _expiry.
    """
    queries = [q for op in ops for q in op["queries"]] if sampler else []
    waits = Counter(statuses[id(q)] or "unsupported" for q in queries)
    passed = node["call_outcome"] == "passed"
    # Every wait of a sampler which did not stop is unknown, whatever its samples say.
    missing = ["sampler_not_stopped"] if control in ("lock_wait", "no_lock", "sampling_failure", "sampler_off") \
        and sampler and sampler["stopped"] is not True else []
    if control == "lock_wait":
        if not any(statuses[id(q)] == "sampled_lock" and q["error"] and q["error"]["sqlstate"] in DEADLINE_SQLSTATES
                for q in queries):
            missing.append("no_lock_sample_on_the_refused_sql")
        if not passed:  # the original assertion compares persisted state after the wait
            missing.append("original_rollback_assertion_not_passed")
    elif control == "no_lock":
        if not waits["sampled_no_lock"]:
            missing.append("no_known_sample")
        if waits["sampled_lock"]:
            missing.append("unexpected_lock_sample")
        if waits["unsupported"]:
            missing.append("wait_not_supported_by_samples")
    elif control == "sampling_failure":
        if not sampler or not sampler["attempts"] or not sampler["errors"]:
            missing.append("no_actual_sampling_failure")
        if not any(q["wait"]["unknown_samples"] for q in queries):
            missing.append("no_failed_sample_on_product_sql")
        if set(waits) - {"unknown"}:
            missing.append("failed_sample_not_unknown")
    elif control == "sampler_off":
        if not sampler or sampler["attempts"] or sampler["errors"] or not ops or set(waits) - {"unknown"}:
            missing.append("sampler_off_not_observed")
    elif control == "unloaded":
        if not passed:
            missing.append("original_test_not_passed_without_probe")
    elif control == "rollback":
        if node["call_outcome"] != "failed":
            missing.append("rollback_control_call_not_failed")
        if exit_code != 1:
            missing.append("rollback_control_exit_not_nonzero")
        if node["raised_class"] not in DEADLINE_ERROR_CLASSES:
            missing.append("rollback_control_raised_class_not_deadline_conflict")
        if node["raised_is_deadline"] is not True:
            missing.append("rollback_control_deadline_not_confirmed")
        if node["case_error_class"] not in DEADLINE_ERROR_CLASSES or node["case_error_class"] != node["raised_class"]:
            missing.append("rollback_control_junit_error_class_mismatch")
        if node["rollback"] != "unchanged":
            missing.append("persisted_state_not_confirmed")
    return missing


def _expected_junit_classname(nodeid: str) -> str:
    module_path = nodeid.split("::", 1)[0]
    if module_path.endswith(".py"):
        module_path = module_path[:-3]
    return module_path.replace("/", ".")


def _identity_ref(classname: str, name: str) -> str:
    return _node_ref(f"{classname.replace('.', '/')}.py::{name}")


def _resolve_selected_labels(labels: list[str] | tuple[str, ...] | None) -> tuple[str, list[str]]:
    """Validate optional matrix labels and return (run_scope, ordered_labels)."""
    if not labels:
        return "full", list(SUMMARY_ORDER)
    unknown = list(dict.fromkeys(label for label in labels if label not in MATRIX_GROUP_BY_LABEL))
    if unknown:
        raise SystemExit(f"Unknown matrix label(s): {', '.join(unknown)}")
    duplicates = [label for label, count in Counter(labels).items() if count > 1]
    if duplicates:
        raise SystemExit(f"Duplicate matrix label(s): {', '.join(duplicates)}")
    selected = [label for label in SUMMARY_ORDER if label in labels]
    return "full" if len(selected) == len(SUMMARY_ORDER) else "partial", selected


def _expected_node_refs_for_spec(spec: dict) -> dict[str, str]:
    nodes = spec["expected_nodes"] if spec["expected_nodes"] is not None else (TOOLING_TARGET_NODE,)
    return {_node_ref(n): n for n in nodes}


def _validate_run_meta(meta: dict, rejected: list[str]) -> list[str]:
    errors = [f"meta_invalid{item}" for item in sorted(set(rejected))]
    if meta.get("baseline_sha") != BASELINE_SHA:
        errors.append("meta_baseline_sha_mismatch")
    if meta.get("candidate_sha") != CANDIDATE_SHA:
        errors.append("meta_candidate_sha_mismatch")
    if meta.get("sample_ms") != MATRIX_SAMPLE_MS:
        errors.append("meta_sample_ms_mismatch")
    version = meta.get("preflight_pg_server_version_num", meta.get("pg_server_version_num"))
    if not _is_strict_int(version) or not 160000 <= version < 170000:
        errors.append("meta_invalid_pg_version")
    return errors


def _add_unique_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _selected_scope(meta: dict, expected_labels) -> tuple[str, list[str]]:
    if expected_labels is not None:
        return _resolve_selected_labels(expected_labels)
    recorded = meta.get("selected_labels")
    if recorded is not None and (not recorded or None in recorded):
        raise SystemExit("Invalid selected_labels in run-meta.json")
    run_scope, selected = _resolve_selected_labels(recorded)
    if meta.get("run_scope") == "full" and run_scope != "full":
        raise SystemExit("run_scope='full' requires all matrix labels in selected_labels")
    return run_scope, selected


def _check_identity(raw: dict, spec: dict, meta: dict, reasons: list[str]) -> bool:
    """Compare what the group really executed with the one matrix contract."""
    variant = spec["variant"]
    source = {"baseline": BASELINE_SHA, "candidate": CANDIDATE_SHA}.get(variant, meta.get("head"))
    plugin = spec["expects_plugin_receipt"]
    rollback_sha = meta.get("rollback_harness_sha256") if spec["label"] == "baseline-4ms-rollback" else None
    checks = {
        f"label_mismatch:{raw.get('label')}!={spec['label']}": raw.get("label") == spec["label"],
        "source_mismatch": raw.get("source") == source,
        "source_tree_mismatch": raw.get("source_tree") == meta.get(f"tree_{variant}"),
        "source_not_verified": raw.get("source_verified_before") is True and raw.get("source_verified_after") is True,
        "head_mismatch": raw.get("head") == meta.get("head"),
        "probe_sha_mismatch": raw.get("probe_sha256") == meta.get("probe_sha256"),
        "tooling_test_sha_mismatch": raw.get("tooling_test_sha256")
            == (meta.get("tooling_test_sha256") if variant == "submission" else None),
        "rollback_harness_sha_mismatch": raw.get("rollback_harness_sha256") == rollback_sha,
        "delay_mismatch": raw.get("delay_ms") == spec["delay_ms"],
        "sample_ms_mismatch": raw.get("sample_ms") == (MATRIX_SAMPLE_MS if plugin else None),
        "sampler_mismatch": raw.get("sampler") == spec["sampler"],
        "node_refs_mismatch": raw.get("node_refs") == _expected_node_refs_for_spec(spec),
    }
    failed = [reason for reason, holds in checks.items() if not holds]
    for reason in failed:
        _add_unique_reason(reasons, reason)
    return bool(failed)


# An unreadable one of these cannot pass for a missing one: it refuses the group's receipts.
_TRUST_FIELDS = {"run_id": "exit", "receipt_sha256": "exit", "pg_server_version_num": "exit",
    "receipt_rejected_fields": "exit", "counts": "junit", "cases": "junit"}


def _malformed_fields(written: object, raw: dict, rejected: list[str]) -> set[str]:
    """Exit fields which are there but not wholly readable. One left out or null is missing, not malformed."""
    names = {item.split(".")[1].removesuffix("[]") for item in rejected if item.startswith(".")}
    malformed = {name for name in names if isinstance(written, dict) and written.get(name) is not None}
    return malformed | ({"counts"} if raw.get("counts") is not None and set(raw["counts"]) != set(_OUTCOMES) else set())


def _exit_outcome(raw: dict, rejected: list[str], malformed: set[str]) -> tuple[int | None, str]:
    """Only an integer is an exit code, and only the runner's explicit flag is a timeout."""
    code, timed_out = raw.get("exit_code"), raw.get("timed_out")
    if "timed_out" in malformed:
        return None, UNKNOWN
    if code is not None and timed_out is not True:
        return code, "passed" if code == 0 else "nonzero"
    if code is None and timed_out is True and ".exit_code" not in rejected:
        return None, "timeout"
    return None, UNKNOWN


def _read_timing_file(path: Path, reasons: list[str]) -> list[dict]:
    rows, dropped = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(_project_receipt_row(json.loads(line), dropped))
            except ValueError:
                dropped.append("<malformed>")
    for item in sorted(set(dropped)):
        _add_unique_reason(reasons, f"receipt_schema:{item}")
    return [] if dropped else rows  # a partly rejected receipt cannot prove a measurement


def _all_cases_prove(testcases: dict[str, list[dict]]) -> bool:
    return all(_case_elements(case) is not None for own in testcases.values() for case in own)


def _read_results(raw: dict, malformed: set[str], exit_code: int | None, testcases: dict[str, list[dict]],
        phases: dict[str, set[tuple[str, str]]] | None, expected: set[str] | None,
        ) -> tuple[list[str], dict[str, list[dict]], dict[str, int | str]]:
    """Compare JUnit, its totals, the exit code and ONE execution's phases (None: no such file), node by node.

    Returns why they cannot be one execution's, the executions of each node which fit all of them together, and the sums
    which all of those share. Whatever one source lacks is missing and contradicts nothing; another one may still
    prove it. A contradicted node has no execution left. The readable part of a malformed JUnit field can prove a
    failure, never that there was none. JUnit's totals name no node: they can contradict the rest, but while a node has
    neither a testcase nor a phase of its own they may be another one's, and prove nothing.
    """
    counts = None if raw.get("counts") is None else {k: v for k, v in raw["counts"].items() if v is not None}
    readable = raw.get("cases") is not None and "cases" not in malformed
    cases_whole = readable and _all_cases_prove(testcases)
    tally = dict.fromkeys(_OUTCOMES, 0) | Counter(case["outcome"] for own in testcases.values() for case in own)
    refs = {*(expected or ()), *testcases, *(phases or ())}
    # Without a second source: every node has a testcase, and the totals are exactly theirs.
    junit_whole = phases is None and cases_whole and counts == tally and refs == set(testcases)
    by_junit = {ref: _junit_executions(testcases[ref], junit_whole) if ref in testcases else list(_EXECUTIONS) for ref in refs}
    by_phase = {ref: _phase_executions((phases or {}).get(ref, ())) for ref in refs}
    agreed = {ref: [e for e in by_junit[ref] if e in by_phase[ref]] for ref in refs}

    def may_fail(executions):
        return any("failed" in e.values() for e in executions)

    found = []
    contradicted = {ref for ref in refs if not agreed[ref]}
    if readable and not cases_whole:
        found.append("junit_case_elements_mismatch")
    if not all(by_phase.values()):
        found.append("impossible_node_phases")
    if phases is not None and cases_whole:
        foreign = (set(phases) ^ set(testcases)) - (expected or set())  # not this group's, and only one of the two has it
        contradicted |= foreign
        found += ["junit_phase_nodes_mismatch"] * bool(foreign)
        found += ["junit_phase_outcome_mismatch"] * any(by_phase[ref] and ref in phases and ref in testcases for ref in refs
            if not agreed[ref])
    # Totals alone do not name the nodes they are of: they can contradict the exit, but prove nothing about these nodes.
    written, named = testcases if cases_whole else None, cases_whole or phases is not None
    # Either source may be right about a contradicted node, so it proves nothing about the other ones.
    fits = named and counts is not None and _solve({ref: agreed[ref] or [*by_junit[ref], *by_phase[ref]] or list(_EXECUTIONS)
        for ref in refs}, counts, written, None) is not None
    if named and counts is not None and not fits:
        found.append("junit_counts_mismatch")
        # The totals have fewer of some outcome than the other nodes do: any of these may be the wrong one.
        own = {ref: tuple(c["outcome"] for c in testcases.get(ref, ())) if cases_whole else
            _agreed(agreed[ref], lambda seen: _outcomes_of(_junit_testcases(seen))) for ref in refs - contradicted}
        own = {ref: outcomes for ref, outcomes in own.items() if outcomes != UNKNOWN}
        known = Counter(outcome for outcomes in own.values() for outcome in outcomes)
        contradicted |= {ref for ref, outcomes in own.items() if any(counts.get(k, known[k]) < known[k] for k in outcomes)}
    usable = counts if fits and "counts" not in malformed and not contradicted else None
    evidenced = {ref for ref in refs if testcases.get(ref) or (phases or {}).get(ref)}

    def together(code, totals):
        return _solve({ref: list(_EXECUTIONS) if ref in contradicted else agreed[ref] for ref in refs}, totals, written, code)

    # An exit says nothing about nodes of which there is no result at all, nor does 1 if the failure may be unreadable.
    says = exit_code if (any(tally.values()) or any((counts or {}).values()) or phases) \
        and not (exit_code == 1 and "cases" in malformed) else None
    failed = any((counts or {}).get(k) or tally[k] for k in ("failure", "setup_error")) \
        or any(end == "failed" for seen in (phases or {}).values() for _, end in seen)
    # As many testcases as nodes, none of them an error, leave no failure to explain exit 1, whichever nodes they are of.
    all_ended_well = not named and not failed and "counts" not in malformed and sum((counts or {}).values()) >= len(refs) > 0
    solved = None if exit_code == 0 and failed or says == 1 and all_ended_well else together(says, usable)
    kept = agreed  # beside a contradicted exit, or without any result of a node, only what each node's own results say
    if solved is None:
        found.append("exit_code_result_mismatch")
        solved = together(None, usable)
        # Exit 0 denies every node which failed. Exit 1 denies that all passed: none which one source alone would let fail
        # is proven to have passed, and without such a one, none is.
        contradicted |= {ref for ref, own in solved[0].items() if all("failed" in e.values() for e in own)} if exit_code == 0 else \
            {ref for ref in refs if may_fail(by_junit[ref]) or may_fail(by_phase[ref])} or refs
    elif named and evidenced:
        solved = solved if evidenced == refs else together(says, None)
        kept = solved[0]
    ends = {ref: [] if ref in contradicted else kept[ref] for ref in refs}
    if kept is agreed or "cases" in malformed or not all(ends.values()) or "junit_counts_mismatch" in found:
        return found, ends, dict.fromkeys(_SUMS, UNKNOWN)
    return found, ends, solved[1]


def _judge_receipts(path: Path, raw: dict, malformed: set[str], spec: dict, exit_code: int | None, exit_status: str,
        identity_mismatch: bool, testcases: dict[str, list[dict]], expected: set[str] | None, reasons: list[str],
        ) -> tuple[dict, list[dict], dict[str, set[tuple[str, str]]], dict[str, list[dict]], dict[str, int | str]]:
    """Decide ONCE whether this group's receipts may be read, and how each node can have run; every later field follows.

    Where the timing file comes from is decided first: another execution's neither proves nor contradicts anything here.

    bound: timing file, PostgreSQL version and exit code are provably one execution's.
    single_only: nothing contradicts, but proof is missing (an older receipt, or no probe).
        Readable alone, never paired.
    untrusted: contradictory, partly unreadable, or without an integer exit code or a timing file which
        ends in its one session record. No timing row or phase is returned, so no measurement from it can reach the
        summary. A node keeps what its own evidence proves: the timing file's only if the exit receipt's hash names
        this very file, and no row which its own session record denies.
    """
    plugin, present = spec["expects_plugin_receipt"], path.exists()
    missing: list[str] = []
    refused = [f"malformed_{part}_{field}" for field, part in _TRUST_FIELDS.items() if field in malformed]
    rows: list[dict] = []
    phases: dict[str, set[tuple[str, str]]] = {}
    denied: set[tuple[str, str]] = set()
    same_file = other_run = disputed = False
    if plugin and not present:
        refused.append("missing_probe_receipt")
    elif not plugin:
        missing.append("probe_not_loaded")
        refused += ["unexpected_probe_receipt"] * present
    else:
        rows = _read_timing_file(path, reasons)
        runs = [row for row in rows if row["type"] == "run"]
        run_id = runs[0]["run_id"] if len(runs) == 1 and rows[0] is runs[0] else None
        if not rows or raw.get("receipt_rejected_fields"):  # the runner already dropped part of it
            refused.append("unreadable_probe_receipt")
        if rows:
            missing += [f"exit_{field}_missing" for field in ("run_id", "receipt_sha256")
                if raw.get(field) is None and field not in malformed]
            missing += ["exit_pg_version_missing"] * ("pg_server_version_num" not in raw)
            missing += ["receipt_run_id_missing"] * (run_id is None)
        if None not in (run_id, raw.get("run_id")) and raw["run_id"] != run_id:
            refused.append("run_id_mismatch")
        same_file = raw.get("receipt_sha256") == _file_sha256(path)
        if not same_file and raw.get("receipt_sha256") is not None:
            refused.append("receipt_sha256_mismatch")
        # Versions which are there are compared whatever else is missing; that there is none needs the whole binding.
        claimed, measured = raw.get("pg_server_version_num"), _receipt_pg_versions(rows)
        if rows and "pg_server_version_num" not in malformed and (
                claimed is not None and any(version not in (None, claimed) for version in measured)
                or not missing and claimed != _single_pg_version(measured)):
            refused.append("exit_pg_version_mismatch")
        recorded = [row for row in rows if row["type"] == "phase"]
        for row in recorded:
            phases.setdefault(row["node_ref"], set()).add((row["phase"], row["outcome"]))
        if any(count > 1 for count in Counter((row["node_ref"], row["phase"]) for row in recorded).values()):
            refused.append("duplicate_node_phase")
        if any(count > 1 for count in Counter(row["node_ref"] for row in rows if row["type"] == "test").values()):
            refused.append("duplicate_test_nodes")
        # Only one session record, written last, shows that this file is the whole execution.
        sessions = [row for row in rows if row["type"] == "session"]
        if rows and len(sessions) != 1:
            refused.append("duplicate_session_record" if sessions else "missing_session_record")
        elif rows and rows[-1] is not sessions[0]:
            refused.append("session_not_last_record")
        elif rows:
            disputed = exit_code is not None and sessions[0]["exitstatus"] != exit_code
            refused += ["session_exit_mismatch"] * disputed
            written = Counter((row["phase"], row["outcome"]) for row in recorded)
            if sessions[0]["phase_counts"] != {":".join(ended): n for ended, n in written.items()}:
                refused.append("phase_counts_mismatch")
                denied = {ended for ended, n in written.items() if sessions[0]["phase_counts"].get(":".join(ended), 0) < n}
        # Only an ID or a hash which differs shows another execution. Two exits which differ do not: neither is known to be
        # this one's then. Without the hash another server version leaves the file's rows out, but decides no more than that.
        foreign = bool({"run_id_mismatch", "receipt_sha256_mismatch"} & set(refused))
        other_run, disputed = foreign or not same_file and "exit_pg_version_mismatch" in refused, disputed and not foreign
    valid_exit = None if disputed else exit_code
    found, ends, totals = _read_results(raw, malformed, valid_exit, testcases, phases if rows and not other_run else None, expected)
    refused += found
    for reason in refused:
        _add_unique_reason(reasons, reason)
    # Both already have their own reason in the summary.
    refused += ["process_timeout" if exit_status == "timeout" else "exit_code_unknown"] * (exit_code is None)
    refused += ["identity_mismatch"] * identity_mismatch
    trust = "untrusted" if refused else "single_only" if missing else "bound"
    binding = {"expected": plugin, "trust": trust, "proven": trust == "bound", "reasons": [*missing, *refused]}
    if refused and rows and not other_run and (denied or not same_file):
        # These rows can contradict a node, but not prove one.
        proving = {ref: seen - denied for ref, seen in phases.items()} if same_file else None
        _, proven, alone = _read_results(raw, malformed, valid_exit, testcases, proving, expected)
        totals = alone if all(ends.values()) else totals
        ends = {ref: proven.get(ref, []) if own else [] for ref, own in ends.items()}
    return (binding, [], {}, ends, totals) if refused else (binding, rows, phases, ends, totals)


def _collected_identities(raw: dict, malformed: set[str]) -> Counter | None:
    """The whole file's nodes, or None if the separate collection does not name every one of them."""
    if not raw.get("collected_cases") or "collected_cases" in malformed:
        return None
    return Counter((c["classname"], c["name"]) for c in raw["collected_cases"])


def _check_tooling(expected: Counter | None, exit_code: int | None, actual: Counter | None,
        written: dict[tuple[str, str], list[dict]], reasons: list[str]) -> None:
    """The tool's own tests count only as one whole passing file, 6ms PostgreSQL control included."""
    if exit_code not in (0, None):  # a missing code already has its own reason
        _add_unique_reason(reasons, f"tooling_exit_not_zero:{exit_code}")
    if expected is None:
        _add_unique_reason(reasons, "tooling_collection_unknown")
    elif actual is not None:
        for kind, nodes in (("missing", expected - actual), ("unexpected", actual - expected)):
            if nodes:
                _add_unique_reason(reasons, f"tooling_{kind}_nodes:{nodes.total()}")
    control = (_expected_junit_classname(TOOLING_TARGET_NODE), TOOLING_6MS_CONTROL)
    # Without JUnit cases (None) no node is known to be missing or not to have passed.
    if actual is not None and _call_end(_junit_executions(written.get(control, []))) != "passed":
        _add_unique_reason(reasons, "tooling_6ms_control_not_passed")


def _check_junit(raw: dict, malformed: set[str], spec: dict, exit_code: int | None,
        reasons: list[str]) -> dict[str, list[dict]]:
    """Validate JUnit identity; return every node's own testcases, in the order pytest wrote them."""
    for field in ("counts", "cases"):
        if raw.get(field) is None and field not in malformed:
            _add_unique_reason(reasons, f"missing_junit_{field}")
    cases_known = raw.get("cases") is not None and "cases" not in malformed  # a node may be in the unreadable part
    # A result which cannot be read still belongs to its node: dropping it would leave the node's other one alone.
    valid = [c for c in raw.get("cases") or [] if c is not None and None not in (c["classname"], c["name"])]
    written: dict[tuple[str, str], list[dict]] = {}
    for case in valid:
        written.setdefault((case["classname"], case["name"]), []).append(case)
    actual = Counter({identity: 1 if _node_case(own) else len(own) for identity, own in written.items()})
    if any(count > 1 for count in actual.values()):
        _add_unique_reason(reasons, "junit_duplicate_nodes")
    if spec["expected_nodes"] is None:
        _check_tooling(_collected_identities(raw, malformed), exit_code, actual if cases_known else None, written, reasons)
    elif cases_known:
        expected = {(_expected_junit_classname(n), n.split("::", 1)[-1]) for n in spec["expected_nodes"]}
        if expected - set(actual):
            _add_unique_reason(reasons, "junit_missing_expected_nodes")
        if set(actual) - expected:
            _add_unique_reason(reasons, "junit_unexpected_nodes")
    return {_identity_ref(*identity): own for identity, own in written.items()}


def _check_phases(phases: dict[str, set[tuple[str, str]]], refs: dict[str, str], reasons: list[str]) -> None:
    if set(phases) - set(refs):
        _add_unique_reason(reasons, "unexpected_phase_nodes")
    if set(refs) - set(phases):
        _add_unique_reason(reasons, "missing_phase_nodes")
    for seen in (phases.get(ref, set()) for ref in refs):
        if not {"setup", "teardown", *(["call"] if ("setup", "passed") in seen else [])} <= {phase for phase, _ in seen}:
            _add_unique_reason(reasons, "missing_node_phase")


def _check_sampler(record: dict, spec: dict, audit: dict, reasons: list[str]) -> None:
    settings, sampler = record["settings"], record["sampler"]
    if settings["delay_ms"] != spec["delay_ms"]:
        _add_unique_reason(reasons, "receipt_delay_mismatch")
    if settings["sampler"] != spec["sampler"]:
        _add_unique_reason(reasons, "receipt_sampler_mismatch")
    if settings["sample_ms"] != MATRIX_SAMPLE_MS:
        _add_unique_reason(reasons, "receipt_sample_ms_mismatch")
    if sampler["mode"] != spec["sampler"]:
        _add_unique_reason(reasons, "receipt_sampler_mode_mismatch")
    if sampler["stopped"] is not True:
        audit["sampler_stop_failures"] += 1
        _add_unique_reason(reasons, "sampler_stop_failure")
    if spec["sampler"] == "off" and (sampler["attempts"] or sampler["errors"]):
        _add_unique_reason(reasons, "sampler_off_activity")
    if spec["sampler"] == "live" and sampler["errors"]:
        _add_unique_reason(reasons, "live_sampler_error")


def _assess_node(spec: dict, nodeid: str, call: str, record: dict | None, waits: dict[int, str | None], case: dict | None,
        audit: dict, reasons: list[str], *, exit_code: int | None = None) -> tuple[dict, list[dict]]:
    """Judge one original test node: measured, honestly not reached, or missing evidence."""
    contract, name = NODE_CONTRACTS[nodeid], nodeid.split("::")[-1]
    ops = [op for op in (record or {}).get("operations", ()) if op["phase"] == "call"]
    own = [op for op in ops if op["kind"] == contract["kind"]]
    outcome = call if call in _ENDS else None
    called = outcome in ("passed", "failed")
    problems: list[str] = []
    not_reached: list[str] = []
    properties = (case or {}).get("properties") or {}
    raised_class = properties.get("baseline_raised_class")
    root_conflict = ROOT_CONFLICT_ASSERTIONS.get(nodeid) if outcome == "passed" else None
    if raised_class is not None and raised_class not in CANCELLED_SQL_CLASSES:  # older harnesses judged those by SQLSTATE
        root_conflict = {"True": True, "False": False}.get(properties.get("baseline_raised_is_deadline"))
    expiries = [_expiry(op, root_conflict_received=root_conflict) for op in own]
    ended = any(e["cause"] == "root_deadline" for e in expiries)
    # The last refusal is what ended the node; without an observed operation there is no answer.
    expiry = next((e for e in reversed(expiries) if e["cause"]),
        expiries[-1] if expiries else {"cause": UNKNOWN, "evidence": None, "sqlstate": None})
    if called and spec["expects_plugin_receipt"]:
        for op in ops:
            for problem in [*_audit_operation(op, spec["delay_ms"], audit), *_wait_problems(op, spec["sampler"], record["sampler"], waits)]:
                _add_unique_reason(problems, problem)
        if contract["kind"] is not None:
            if not ops:
                problems.append("empty_call_operations")
            elif not own:
                problems.append("missing_expected_operation_kind")
            reached = {stage["name"] for op in own for stage in op["stages"]}
            not_reached = sorted(contract["stages"] - reached)
            not_reached += [f"operation_{n}" for n in range(len(own) + 1, contract["operations"] + 1)]
            if not_reached and not ended:
                problems.append("missing_stage_without_deadline_evidence")
            if len(own) > contract["operations"]:
                problems.append("excess_operations")
            if spec["sampler"] != "off" and record is not None and not record["sampler"]["attempts"]:
                problems.append("no_sampling_attempt")
    fault = _fault_properties(spec, nodeid)
    enqueued = any(op["parser_enqueue_completed"] for op in own)
    key_after_enqueue: bool | str = UNKNOWN
    rollback = "not_observed"
    if fault and called:
        reached_raw, unchanged = (properties.get(key) for key in fault)
        if reached_raw is None or unchanged is None:
            problems.append("missing_rollback_evidence")
        if unchanged is not None:
            rollback = "unchanged" if unchanged == "True" else "changed"
            audit["rollback_violations"] += rollback == "changed"
        if reached_raw is not None:
            expected_fault = "audit" if nodeid == ROOT_REGRESSION_NODES[5] else "key_after_enqueue"
            try:
                reached_list = json.loads(reached_raw)
            except ValueError:
                reached_list = None
            if not isinstance(reached_list, list) or any(item != expected_fault for item in reached_list):
                problems.append("unexpected_fault_marker")
            elif expected_fault == "key_after_enqueue":
                key_after_enqueue = "key_after_enqueue" in reached_list
                if key_after_enqueue and own and not enqueued:
                    problems.append("fault_reached_without_enqueue")
                elif not key_after_enqueue and own and enqueued:
                    problems.append("enqueue_without_fault_reached")
    elif outcome == "passed" and nodeid in PERSISTED_STATE_ASSERTIONS:
        rollback = "asserted_by_original_test"
    node = {
        "node_ref": _node_ref(nodeid),
        "node": name,
        "call_outcome": outcome,
        "case_error_class": (case or {}).get("error_class"),
        "raised_class": raised_class,
        "raised_is_deadline": None if raised_class is None else True if ended else False if root_conflict is False else UNKNOWN,
        "measurement_reasons": problems,
        "operations_expected": contract["operations"],
        "operations_observed": len(own) if record else UNKNOWN,
        "not_reached": not_reached if record else UNKNOWN,
        "deadline_reached": UNKNOWN if expiry["cause"] == UNKNOWN else expiry["cause"] == "root_deadline",
        "expiry": expiry,
        "parser_enqueue_completed": enqueued if own else UNKNOWN,
        "key_after_enqueue": key_after_enqueue,
        "rollback": rollback,
        "waits": dict(Counter(waits[id(q)] or UNKNOWN for op in ops for q in op["queries"])) if record else UNKNOWN,
        "sampler_attempts": record["sampler"]["attempts"] if record else UNKNOWN,
        "sampler_errors": record["sampler"]["errors"] if record else UNKNOWN,
        "control": None,
    }
    for problem in problems:
        _add_unique_reason(reasons, f"{problem}:{name}")
    control = spec["controls"].get(nodeid)
    if control:
        missing = (
            _assess_control(control, node, own, record["sampler"] if record else None, waits, exit_code=exit_code)
            if called
            else [{"skipped": "call_skipped", UNKNOWN: "call_unknown"}.get(call, call)]
        )
        node["control"] = {"name": control, "established": not missing, "reasons": missing}
    return node, ops


def _unread_node(spec: dict, nodeid: str, case: dict | None, call: str) -> dict:
    """An untrusted group: JUnit's own outcome, and unknown for all a timing file would show."""
    control = spec["controls"].get(nodeid)
    return {
        "node_ref": _node_ref(nodeid),
        "node": nodeid.split("::")[-1],
        "call_outcome": call if call in ("passed", "failed") else None,
        "case_error_class": (case or {}).get("error_class"),
        "measurement_reasons": ["receipt_untrusted"],
        "operations_expected": NODE_CONTRACTS[nodeid]["operations"],
        **dict.fromkeys(("raised_class", "raised_is_deadline", "operations_observed", "not_reached", "deadline_reached",
            "parser_enqueue_completed", "key_after_enqueue", "rollback", "waits", "sampler_attempts", "sampler_errors"), UNKNOWN),
        "expiry": {"cause": UNKNOWN, "evidence": None, "sqlstate": UNKNOWN},
        "control": {"name": control, "established": UNKNOWN, "reasons": ["receipt_untrusted"]} if control else None,
    }


def _operation_summary(op: dict, node: dict, waits: dict[int, str | None]) -> dict:
    def rounded(value):
        return round(value, 2) if value is not None else None

    def totals(item):
        return {
            **{key: item[key] for key in ("sql_count", "incomplete_sql_count", "deadline_sql_count")},
            **{key: rounded(item[key]) for key in ("injected_ms", "execute_ms", "observer_ms")},
            "total_ms": rounded(item["end_ms"] - item["start_ms"]) if item["end_ms"] is not None else None,
            "root_remaining_end_ms": rounded(item.get("root_remaining_end_ms")),
            "error": item["error"],
        }

    timed = [q for q in op["queries"] if q["execute_ms"] is not None]
    longest = max(timed, key=lambda q: q["execute_ms"], default=None)
    return {
        "node_ref": node["node_ref"],
        "node": node["node"],
        "operation_id": op["id"],
        "kind": op["kind"],
        "http_status": op.get("http_status"),
        **totals(op),
        "parser_enqueue_attempted": op["parser_enqueue_attempted"],
        "parser_enqueue_completed": op["parser_enqueue_completed"],
        "wait_counts": dict(Counter(waits[id(q)] or UNKNOWN for q in op["queries"])),
        "query_errors": [q["error"] for q in op["queries"] if q["error"]],
        "longest_execute": None if longest is None else {"execute_ms": rounded(longest["execute_ms"]),
            "wait": waits[id(longest)] or UNKNOWN, "lock_wait_ms": None, "error": longest["error"]},
        "budgets": [{key: (round(value, 3) if _is_finite_number(value) else value) for key, value in b.items()}
            for b in op.get("budgets") or []],
        "stages": [{"id": s["id"], "parent": s["parent"], "name": s["name"], **totals(s)} for s in op["stages"]],
    }


def _summarize_group(output_dir: Path, spec: dict, meta: dict, audit: dict) -> dict:
    label, plugin = spec["label"], spec["expects_plugin_receipt"]
    reasons: list[str] = []
    rejected: list[str] = []
    written = _load_json(output_dir / f"{label}-exit.json")
    raw = _project(written, EXIT_SCHEMA, rejected)
    if raw is None:
        raw = {}
        _add_unique_reason(reasons, "malformed_exit_record")
    for item in sorted(set(rejected)):
        _add_unique_reason(reasons, "exit_schema:" + item)
    for item in raw.get("receipt_rejected_fields") or []:
        _add_unique_reason(reasons, f"receipt_schema:{item}")
    identity_mismatch = _check_identity(raw, spec, meta, reasons)
    malformed = _malformed_fields(written, raw, rejected)
    exit_code, exit_status = _exit_outcome(raw, rejected, malformed)
    if exit_code is None:
        _add_unique_reason(reasons, "process_timeout" if exit_status == "timeout" else "exit_code_unknown")
    elif exit_code not in (0, 1):
        _add_unique_reason(reasons, f"abnormal_exit_code:{exit_code}")
    testcases = _check_junit(raw, malformed, spec, exit_code, reasons)
    junit_known = raw.get("cases") is not None and "cases" not in malformed and _all_cases_prove(testcases)

    receipt_path = output_dir / f"{label}.jsonl"
    receipt_present = receipt_path.exists()
    refs = _expected_node_refs_for_spec(spec)
    # Every node which should have a result; None: which ones should is not known, so there is no total.
    collected = _collected_identities(raw, malformed)
    expected_refs = set(refs) if spec["expected_nodes"] is not None else \
        None if collected is None else {_identity_ref(*identity) for identity in collected}
    binding, rows, phases, ends, totals = _judge_receipts(
        receipt_path, raw, malformed, spec, exit_code, exit_status, identity_mismatch, testcases, expected_refs, reasons)
    if any(ends[ref] and all(len(_junit_testcases(seen)) > len(own) for seen in ends[ref]) for ref, own in testcases.items()):
        _add_unique_reason(reasons, "junit_missing_testcase")  # the node has another one, which the other evidence proves
    cases = {ref: _node_case(own) for ref, own in testcases.items()}
    untrusted = binding["trust"] == "untrusted"
    versions = UNKNOWN if untrusted else _receipt_pg_versions(rows)
    session, records = None, {}
    timed = plugin and not untrusted
    if timed:
        session = rows[-1]  # judged above: the only one
        _check_phases(phases, refs, reasons)
        tests = [r for r in rows if r["type"] == "test"]
        records = {r["node_ref"]: r for r in tests}
        if set(records) - set(refs):
            _add_unique_reason(reasons, "unexpected_test_nodes")
        if set(refs) - set(records):
            _add_unique_reason(reasons, "missing_test_nodes")
        for record in tests:
            _check_sampler(record, spec, audit, reasons)
            known: set[int] = set()
            for op in record["operations"]:
                if op["id"] <= 0 or op["id"] in known or (op["parent"] is not None and op["parent"] not in known):
                    _add_unique_reason(reasons, "malformed_operation_record")
                known.add(op["id"])
    calls = {ref: _call_end(executions) for ref, executions in ends.items()}
    effective = setup_errors = teardown_errors = skipped = UNKNOWN
    unseen = 0
    if expected_refs is not None:
        skipped = totals["skipped"]  # `counts` and `cases` keep what was written
    expected_calls = spec["expected_calls"]
    # Otherwise nothing was counted: the refusal, missing_junit_*, malformed_junit_* or the collection already says so.
    if expected_refs is not None and (timed or (junit_known and not untrusted)):
        unseen = sum(call == UNKNOWN for call in calls.values())
        effective, setup_errors, teardown_errors = (totals[k] for k in ("calls", "setup", "teardown"))
        all_setup_errors = effective == 0 and setup_errors == len(ends) > 0
        if effective == 0:
            _add_unique_reason(reasons, "all_setup_errors" if all_setup_errors else "no_effective_calls")
        if setup_errors and not all_setup_errors:
            _add_unique_reason(reasons, f"setup_errors:{setup_errors}")
        if teardown_errors:
            _add_unique_reason(reasons, f"teardown_errors:{teardown_errors}")
    if skipped not in (0, UNKNOWN):
        _add_unique_reason(reasons, f"skipped_cases:{skipped}")
    if unseen:
        _add_unique_reason(reasons, f"calls_unknown:{unseen}")
    if effective != UNKNOWN and expected_calls is not None and effective != expected_calls:
        kind = "partial_calls" if effective < expected_calls else "excess_calls"
        _add_unique_reason(reasons, f"{kind}:{effective}/{expected_calls}")

    # Known only when one execution's own connections all reported the same version.
    pg_version = _single_pg_version(versions) if binding["proven"] else None
    if pg_version is not None and not 160000 <= pg_version < 170000:
        _add_unique_reason(reasons, "pg_version_not_16")

    nodes, operations = [], []
    for nodeid in spec["expected_nodes"] or ():
        ref = _node_ref(nodeid)
        if untrusted:
            nodes.append(_unread_node(spec, nodeid, cases.get(ref), calls[ref]))
            continue
        record = records.get(ref)
        waits = _read_waits(record) if record else {}
        node, ops = _assess_node(spec, nodeid, calls[ref], record, waits, cases.get(ref), audit, reasons, exit_code=exit_code)
        nodes.append(node)
        operations += [_operation_summary(op, node, waits) for op in ops]
    carried = ("source", "source_tree", "source_verified_before", "source_verified_after", "head", "probe_sha256",
        "tooling_test_sha256", "rollback_harness_sha256", "niceness", "delay_ms", "sample_ms", "sampler", "exit_code",
        "elapsed_seconds", "waited_for_quiet_seconds", "host_cpu_busy_percent", "cpu_pressure_some_percent",
        "load_before", "load_after", "counts", "cases")
    return {
        "label": label,
        "declared_label": label,
        "actual_label": raw.get("label"),
        "identity_mismatch": identity_mismatch,
        "run_id": raw.get("run_id"),
        "run_binding": binding,
        "pg_server_version_num": pg_version,
        "receipt_pg_server_versions": versions,
        "exit_pg_server_version_num": raw.get("pg_server_version_num"),  # as written, not evidence by itself
        **{key: raw.get(key) for key in carried},
        "test_exit": {
            "exit_code": exit_code,
            "status": exit_status,
            **{name: totals[key] for name, key in (
                ("passed", "passed"), ("failed", "failure"), ("setup_error", "setup_error"), ("skipped", "skipped"))},
        },
        "receipt_sha256": _file_sha256(receipt_path) if receipt_present else None,
        "session": UNKNOWN if untrusted else session,
        "nodes": nodes,
        "operations": UNKNOWN if untrusted else operations,
        "sampling": {
            "expected_calls": expected_calls,
            "effective_calls": effective,
            "setup_errors": setup_errors,
            "teardown_errors": teardown_errors,
            "skipped": skipped,
            "receipt_expected": plugin,
            "receipt_present": receipt_present,
            "call_operations": UNKNOWN if untrusted else len(operations),
            "complete": not reasons,
            "reasons": reasons,
        },
    }


def summarize_matrix_run(
    output_dir: Path,
    expected_labels: list[str] | tuple[str, ...] | None = None,
    sensitive: dict[str, str] | None = None,
) -> dict:
    """Write the allow-listed summary, keeping test exits, measurement and controls apart."""
    dest = output_dir / SUMMARY_NAME
    if dest.exists():
        raise SystemExit(f"Refusing to overwrite existing summary: {dest}")
    rejected: list[str] = []
    meta = _project(_load_json(output_dir / "run-meta.json"), META_SCHEMA, rejected) or {}
    meta_errors = _validate_run_meta(meta, rejected)
    legacy_preflight = meta.pop("pg_server_version_num", None)
    meta.setdefault("preflight_pg_server_version_num", legacy_preflight)
    run_scope, selected_labels = _selected_scope(meta, expected_labels)
    audit = dict.fromkeys(("budget_violations", "sql_deadline_violations", "boundary_violations",
        "rollback_violations", "sampler_stop_failures"), 0)
    present = [label for label in selected_labels if (output_dir / f"{label}-exit.json").exists()]
    missing_labels = [label for label in selected_labels if label not in present]
    runs = [_summarize_group(output_dir, MATRIX_GROUP_BY_LABEL[label], meta, audit) for label in present]
    label_counts = Counter(r["actual_label"] for r in runs if r["actual_label"] is not None)
    duplicate_labels = sorted(label for label, count in label_counts.items() if count > 1)
    for rec in runs:
        if rec["actual_label"] in duplicate_labels:
            _add_unique_reason(rec["sampling"]["reasons"], f"duplicate_actual_label:{rec['actual_label']}")
            rec["sampling"]["complete"] = False
            rec["identity_mismatch"] = True
    by_label = {r["label"]: r for r in runs}
    paired_comparisons = []
    paired_pg_version_mismatch_delays = []
    paired_pg_version_unknown_delays = []
    for delay in (0, 2, 4):
        b_label, c_label = f"baseline-{delay}ms", f"candidate-{delay}ms"
        b_run, c_run = by_label.get(b_label), by_label.get(c_label)
        if b_run is None and c_run is None:
            continue
        b_pg = b_run["pg_server_version_num"] if b_run is not None else None
        c_pg = c_run["pg_server_version_num"] if c_run is not None else None
        both_present = b_run is not None and c_run is not None
        # None is unknown: a version either group cannot prove is never supplied from elsewhere.
        matched = None if b_pg is None or c_pg is None else b_pg == c_pg and 160000 <= b_pg < 170000
        if both_present and matched is None:
            paired_pg_version_unknown_delays.append(f"{delay}ms")
        if both_present and matched is False:
            paired_pg_version_mismatch_delays.append(f"{delay}ms")
            for pair_run in (b_run, c_run):
                _add_unique_reason(pair_run["sampling"]["reasons"], f"paired_pg_version_mismatch:{delay}ms")
                pair_run["sampling"]["complete"] = False
                pair_run["identity_mismatch"] = True
        paired_comparisons.append({
            "delay_ms": delay,
            "baseline_label": b_label,
            "candidate_label": c_label,
            "baseline_pg_server_version_num": b_pg,
            "candidate_pg_server_version_num": c_pg,
            "both_present": both_present,
            "pg_version_matched": matched,
            "unknown_reasons": {r["label"]: r["run_binding"]["reasons"] or [
                "no_connection_version" if len(r["receipt_pg_server_versions"]) < 2 else "mixed_connection_versions"]
                for r in (b_run, c_run) if r is not None and r["pg_server_version_num"] is None},
        })
    # Groups without the probe have no observed connection, so they cannot report a version.
    pg_version_unknown_labels = [r["label"] for r in runs
        if r["run_binding"]["expected"] and r["pg_server_version_num"] is None]
    controls = [{"label": r["label"], "node": n["node"], **n["control"]} for r in runs for n in r["nodes"] if n["control"]]
    measurement_complete = not missing_labels and all(r["sampling"]["complete"] for r in runs)
    controls_established = not missing_labels and all(c["established"] is True for c in controls)
    exits = {r["label"]: r["test_exit"]["status"] if r["test_exit"]["exit_code"] is None
        else r["test_exit"]["exit_code"] for r in runs}
    untrusted_labels = [r["label"] for r in runs if r["run_binding"]["trust"] == "untrusted"]

    def labels_with(prefix):
        return [r["label"] for r in runs if any(x.startswith(prefix) for x in r["sampling"]["reasons"])]

    abort_path = output_dir / "host-pressure-abort.json"
    summary = {
        **meta,
        "run_scope": run_scope,
        "selected_labels": selected_labels,
        "executed_labels": present,
        "missing_labels": missing_labels,
        "unselected_matrix_labels": [label for label in SUMMARY_ORDER if label not in selected_labels],
        "host_pressure_abort": _project(_load_json(abort_path), ABORT_SCHEMA, []) if abort_path.exists() else None,
        "test_exit_summary": {
            "all_zero": bool(runs) and all(code == 0 for code in exits.values()),
            "nonzero_labels": [label for label, code in exits.items() if _is_strict_int(code) and code != 0],
            "timeout_labels": [label for label, code in exits.items() if code == "timeout"],
            "unknown_labels": [label for label, code in exits.items() if code == UNKNOWN],
            "by_label": exits,
        },
        "sampling_completeness": {
            "run_scope": run_scope,
            "measurement_complete": measurement_complete,
            "controls_established": controls_established,
            "missing_labels": missing_labels,
            "incomplete_labels": [r["label"] for r in runs if not r["sampling"]["complete"]],
            "duplicate_labels": duplicate_labels,
            "identity_mismatch_labels": [r["label"] for r in runs if r["identity_mismatch"]],
            "paired_pg_version_mismatch_delays": paired_pg_version_mismatch_delays,
            "paired_pg_version_unknown_delays": paired_pg_version_unknown_delays,
            "pg_version_unknown_labels": pg_version_unknown_labels,
            "run_binding_unproven_labels": [r["label"] for r in runs
                if r["run_binding"]["expected"] and not r["run_binding"]["proven"]],
            "untrusted_labels": untrusted_labels,
            "probe_not_loaded_labels": [r["label"] for r in runs if not r["run_binding"]["expected"]],
            "all_setup_error_labels": labels_with("all_setup_errors"),
            "partial_call_labels": labels_with("partial_calls:"),
        },
        "paired_comparisons": paired_comparisons,
        "controls": controls,
        "matrix_cells": [
            {"label": r["label"], "pg_server_version_num": r["pg_server_version_num"],
                "exit_code": exits[r["label"]], "sample_ms": r["sample_ms"], **{key: n[key] for key in ("node",
                "call_outcome", "deadline_reached", "expiry", "parser_enqueue_completed", "key_after_enqueue",
                "rollback", "not_reached", "waits")},
                "sql_counts": UNKNOWN if r["operations"] == UNKNOWN else [[op["sql_count"], op["deadline_sql_count"]]
                    for op in r["operations"] if op["node_ref"] == n["node_ref"]]}
            for r in runs if r["label"] in {f"{v}-{d}ms" for v in ("baseline", "candidate") for d in (0, 2, 4)}
            for n in r["nodes"]
        ],
        "audit": {**audit, "meta_errors": meta_errors, "forbidden_hits": []},
        "runs": runs,
    }

    def conclude(forbidden_hits):
        # What was not read was not audited either.
        clean = not any(audit.values()) and not meta_errors and not forbidden_hits and not untrusted_labels
        complete = (
            measurement_complete
            and controls_established
            and not paired_pg_version_mismatch_delays
            and not paired_pg_version_unknown_delays
            and not (run_scope == "full" and pg_version_unknown_labels)
            and clean
            and len(runs) == len(selected_labels)
        )
        summary["audit"]["forbidden_hits"] = forbidden_hits
        summary["sampling_completeness"].update(audit_clean=clean, selected_scope_complete=complete,
            full_matrix_complete=complete and run_scope == "full")

    conclude([])
    with dest.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(summary, indent=2, allow_nan=False))
    hits = _scan_forbidden_tokens(output_dir, sensitive)
    if hits:
        conclude(hits)
        dest.write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    return summary


def wait_for_quiet_cpu(
    max_psi: float | None,
    timeout_seconds: float,
    streak_needed: int = 2,
    poll_seconds: float = 5.0,
) -> float:
    """Wait until CPU pressure avg10 stays below max_psi for consecutive readings.

    Inspects only host CPU pressure, never test outcomes, and never retries tests.
    """
    if max_psi is None or not _cpu_pressure():
        return 0.0
    started = time.monotonic()
    deadline = started + timeout_seconds
    streak = 0
    while True:
        avg10 = _cpu_pressure()["avg10"]
        streak = streak + 1 if avg10 < max_psi else 0
        if streak >= streak_needed:
            return round(time.monotonic() - started, 3)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Host CPU pressure avg10 stayed >= {max_psi}% (last={avg10}%) for {timeout_seconds}s"
            )
        time.sleep(min(poll_seconds, remaining))


def _run_matrix_group(spec: dict, prepared: dict, out: Path, args: argparse.Namespace, sensitive: dict) -> dict:
    """Run one group from its verified source and persist only allow-listed results."""
    label, plugin, source = spec["label"], spec["expects_plugin_receipt"], prepared["sources"][spec["variant"]]
    root, archive_root = source.root, source.root.parent
    harness = archive_root / ROLLBACK_HARNESS_NAME
    rollback = label == "baseline-4ms-rollback"

    def source_matches():
        return not source.differences() and (
            not rollback or _file_sha256(harness) == prepared["rollback_harness_sha256"])

    verified_before = source_matches()
    if not verified_before:
        raise SystemExit(f"Matrix source for {label} no longer matches its commit")
    nodes = list(spec["expected_nodes"] or (TOOLING_TARGET_NODE,))
    cmd = [args.python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=legacy"]
    if rollback:
        nodes = [str(archive_root / BASELINE_4MS_ROLLBACK_NODE)]
        cmd += ["-c", str(root / "pyproject.toml"), f"--rootdir={archive_root}"]
    run_id = secrets.token_hex(16)  # this launch only; ties the JSONL to the exit receipt
    collected = _collect_tooling_cases(args.python, root, args.dsn) if spec["expected_nodes"] is None else None
    waited = wait_for_quiet_cpu(args.max_cpu_psi, args.wait_quiet_seconds)
    junit = os.memfd_create("matrix-junit")
    try:
        with tempfile.TemporaryDirectory(prefix="parser-timing-") as private:
            receipt = Path(private) / "receipt.jsonl"
            cmd.append(f"--junitxml=/dev/fd/{junit}")
            if plugin:
                cmd += ["-p", "tests.support.native_intake_parser_timing", f"--parser-timing-output={receipt}",
                    f"--parser-timing-run-id={run_id}", f"--parser-timing-delay-ms={spec['delay_ms']}",
                    f"--parser-timing-sample-ms={MATRIX_SAMPLE_MS}", f"--parser-timing-sampler={spec['sampler']}"]
            cpu, pressure = _read_cpu_ticks(), _cpu_pressure()
            load, start = os.getloadavg(), time.monotonic()
            try:
                exit_code = subprocess.run([*cmd, *nodes], cwd=root, env=_matrix_environment(root, args.dsn),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    pass_fds=(junit,), timeout=1500).returncode
            except subprocess.TimeoutExpired:
                exit_code = None
            elapsed = max(0.001, time.monotonic() - start)
            pressure_after = _cpu_pressure()
            rejected: list[str] = []
            receipt_sha256, versions = None, []
            if receipt.exists():
                rows = []
                for line in receipt.read_text(encoding="utf-8").splitlines():
                    try:
                        rows.append(_project_receipt_row(json.loads(line), rejected))
                    except ValueError:
                        rejected.append("<malformed>")
                content = "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows if row is not None).encode()
                with (out / f"{label}.jsonl").open("xb") as stream:
                    stream.write(content)
                receipt_sha256 = hashlib.sha256(content).hexdigest()
                versions = [] if rejected else _receipt_pg_versions(rows)
        with os.fdopen(os.dup(junit), "rb") as stream:
            stream.seek(0)
            parsed = _parse_junit(stream.read())
    finally:
        os.close(junit)
    cases, counts, databases = parsed if parsed is not None else (None, None, {})
    sensitive.update({f"{label}_{key}": value for key, value in databases.items()})
    rec = {
        "label": label,
        "run_id": run_id,
        "receipt_sha256": receipt_sha256,
        "pg_server_version_num": _single_pg_version(versions),
        "head": prepared["head"],
        "source": source.sha,
        "source_tree": source.tree,
        "source_verified_before": verified_before,
        "source_verified_after": source_matches(),
        "probe_sha256": _file_sha256(root / PROBE_PATH),
        "tooling_test_sha256": _file_sha256(root / TOOLING_TARGET_NODE) if spec["variant"] == "submission" else None,
        "rollback_harness_sha256": _file_sha256(harness) if rollback else None,
        "niceness": os.nice(0),
        "delay_ms": spec["delay_ms"],
        "sample_ms": MATRIX_SAMPLE_MS if plugin else None,
        "sampler": spec["sampler"],
        "exit_code": exit_code,
        "timed_out": exit_code is None,
        "elapsed_seconds": round(elapsed, 3),
        "waited_for_quiet_seconds": waited,
        "host_cpu_busy_percent": _cpu_busy_percent(cpu, _read_cpu_ticks()),
        "cpu_pressure_some_percent": (round((pressure_after["total"] - pressure["total"]) / 1e4 / elapsed, 1)
            if pressure and pressure_after else None),
        "load_before": [round(x, 2) for x in load],
        "load_after": [round(x, 2) for x in os.getloadavg()],
        "node_refs": _expected_node_refs_for_spec(spec),
        "counts": counts,
        "cases": cases,
        "receipt_rejected_fields": sorted(set(rejected)),
    }
    if spec["expected_nodes"] is None:
        rec["collected_cases"] = collected
    _write_json(out / f"{label}-exit.json", rec, EXIT_SCHEMA)
    print(f"{label}: exit={exit_code} pressure={rec['cpu_pressure_some_percent']}% waited={waited}s "
        f"counts={counts} elapsed={elapsed:.1f}s load={load[0]:.1f} hostcpu={rec['host_cpu_busy_percent']}%", flush=True)
    return rec


def _print_conclusion(out: Path, summary: dict) -> None:
    print("run_scope:", summary["run_scope"], flush=True)
    print("summary_sha256:", _file_sha256(out / SUMMARY_NAME), flush=True)
    for key in ("test_exit_summary", "sampling_completeness", "controls", "audit"):
        print(f"{key}:", json.dumps(summary[key]), flush=True)


def run_matrix_cli(argv: list[str] | None = None) -> int:
    """Portable serial PG16 matrix runner backed by the checked-in rollback harness."""
    parser = argparse.ArgumentParser(
        description="Run the serial PG16 native parser admission timing matrix into a brand-new directory."
    )
    parser.add_argument("--output-dir", required=True, help="Brand-new directory (must not exist)")
    parser.add_argument("--dsn", default=os.environ.get("INTAKE_TEST_DATABASE_URL"),
        help="Isolated PG16 DSN (default: INTAKE_TEST_DATABASE_URL, which keeps it out of process arguments)")
    parser.add_argument("--repo", default=str(ROOT), help="Worktree root at exact submission HEAD")
    parser.add_argument("--archive-root", help="Brand-new directory for the extracted commits (must not exist)")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter (default: sys.executable)")
    parser.add_argument("--max-cpu-psi", type=float, default=None, help="Optional CPU pressure avg10 quiet gate")
    parser.add_argument("--wait-quiet-seconds", type=float, default=1800.0, help="Max wait for quiet CPU gate")
    parser.add_argument("--summarize-only", action="store_true", help="Only summarize an existing output dir")
    parser.add_argument("labels", nargs="*", help="Optional subset of matrix labels to execute")
    args = parser.parse_args(argv)

    run_scope, selected_labels = _resolve_selected_labels(args.labels)
    # Every group runs in its own cwd, so resolve all paths against the caller's cwd first.
    out = Path(args.output_dir).resolve()
    if args.summarize_only:
        summary = summarize_matrix_run(out, expected_labels=args.labels or None)
        _print_conclusion(out, summary)
        return 0 if summary["sampling_completeness"]["selected_scope_complete"] else 1

    if out.exists():
        raise SystemExit(f"Refusing to reuse existing output directory: {out}")
    if not args.dsn:
        raise SystemExit("--dsn or INTAKE_TEST_DATABASE_URL is required unless --summarize-only is set")
    if not args.archive_root:
        raise SystemExit("--archive-root is required unless --summarize-only is set")
    repo, archive_root = Path(args.repo).resolve(), Path(args.archive_root).resolve()
    if out.is_relative_to(archive_root) or archive_root.is_relative_to(out):
        raise SystemExit("--output-dir and --archive-root must not contain each other")
    if os.sep in args.python:
        args.python = os.path.abspath(args.python)  # keep a virtualenv's symlink

    prepared = prepare_matrix_archives(repo, archive_root)
    sources = prepared["sources"]
    out.mkdir(parents=True)
    server = _postgresql_preflight(args.python, sources["submission"].root, args.dsn)
    version = server.get("server_version_num")
    if version is None or not 160000 <= version < 170000:
        failure = {"stage": "postgresql_connect" if version is None else "postgresql_version",
            "error_class": server.get("error_class"), "sqlstate": server.get("sqlstate"), "server_version_num": version}
        _write_json(out / "preflight-failure.json", failure, PREFLIGHT_SCHEMA)
        print(f"PREFLIGHT_FAILED: {json.dumps(failure)}\nMATRIX_INCOMPLETE", flush=True)
        return 1
    for source in sources.values():
        _verify_import_origins(args.python, source, args.dsn)
    meta = {
        "head": prepared["head"],
        "baseline_sha": sources["baseline"].sha,
        "candidate_sha": sources["candidate"].sha,
        **{f"tree_{variant}": source.tree for variant, source in sources.items()},
        **{key: prepared[key] for key in ("probe_sha256", "tooling_test_sha256", "rollback_harness_sha256")},
        "sample_ms": MATRIX_SAMPLE_MS,
        "preflight_pg_server_version_num": version,  # decided the start; no group's version comes from it
        "run_scope": run_scope,
        "selected_labels": selected_labels,
    }
    _write_json(out / "run-meta.json", meta, META_SCHEMA)
    print(f"Verified meta: {json.dumps(meta)}", flush=True)

    sensitive = {"dsn": args.dsn, "output_path": str(out), "archive_path": str(archive_root), "repo_path": str(repo),
        "host_name": os.uname().nodename}
    aborted_for_pressure = False
    for label in selected_labels:
        try:
            _run_matrix_group(MATRIX_GROUP_BY_LABEL[label], prepared, out, args, sensitive)
        except TimeoutError as exc:
            _write_json(out / "host-pressure-abort.json", {
                "label": label,
                "max_cpu_psi": args.max_cpu_psi,
                "wait_quiet_seconds": args.wait_quiet_seconds,
                "cpu_pressure": _cpu_pressure(),
                "loadavg": [round(x, 2) for x in os.getloadavg()],
                "error_class": type(exc).__name__,
            }, ABORT_SCHEMA)
            aborted_for_pressure = True
            print(f"HOST_PRESSURE_ABORT: label={label} max_cpu_psi={args.max_cpu_psi} "
                f"error_class={type(exc).__name__}", flush=True)
            break

    summary = summarize_matrix_run(out, sensitive=sensitive)
    _print_conclusion(out, summary)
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
    assert "sqlstate" not in BASELINE_4MS_ROLLBACK_HARNESS  # it reports the class, never a verdict from the code
    forbidden_host_markers = ("/" "home" "/", "/.venv/")
    for source in (
        BASELINE_4MS_ROLLBACK_HARNESS,
        inspect.getsource(prepare_matrix_archives),
        inspect.getsource(_run_matrix_group),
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
        **SYNTHETIC_TREES,
        "probe_sha256": "a" * 64,
        "tooling_test_sha256": "b" * 64,
        "rollback_harness_sha256": "c" * 64,
        "sample_ms": MATRIX_SAMPLE_MS,
        "preflight_pg_server_version_num": 160009,
    }
    if run_scope is not None:
        meta["run_scope"] = run_scope
    if selected_labels is not None:
        meta["selected_labels"] = selected_labels
    (directory / "run-meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return meta


SYNTHETIC_TREES = {"tree_submission": "1" * 40, "tree_baseline": "2" * 40, "tree_candidate": "3" * 40}


def _make_synthetic_operation(op_id: int, kind: str, phase: str = "call", parent: int | None = None, *,
        delay_ms: float = 0, sampler: str = "live", stages=(), lock: bool = False,
        enqueued: bool = False, expired: bool = False, sqlstate: str = "57014", until_ms: float = 760.0,
        after_ms: float = 0.0) -> dict:
    """One internally consistent measured operation: a deadline SQL, then one SQL per stage.

    It starts at 10 and its root ends at 760, both after_ms later. lock: a last SQL waits for a lock and is cancelled at until_ms.
    expired: the product refuses after a guard SQL which ended past the root.
    """
    clock, root = after_ms + 11.0, after_ms + 760.0
    queries: list[dict] = []
    totals = ("injected_ms", "execute_ms", "observer_ms")

    def add_query(stage, category, wait="unknown", until=None, error=None):
        nonlocal clock
        start = clock
        execute = start + delay_ms
        clock = execute + 1.0 if until is None else until
        samples = 0 if sampler == "off" else 1
        known = samples if wait != "unknown" else 0
        categories = {"Lock": 1} if wait == "sampled_lock" else {"no_wait_observed": 1} if known else {}
        queries.append({"id": len(queries) + 1, "connection": 1, "stage": stage, "category": category,
            "start_ms": start, "injection_start_ms": start if delay_ms else None,
            "injection_end_ms": execute if delay_ms else None, "injected_ms": float(delay_ms),
            "execute_start_ms": execute, "execute_end_ms": clock, "execute_ms": clock - execute, "observer_ms": 0.0,
            "end_ms": clock, "error": error,
            "wait": {"status": wait, "samples": samples, "known_samples": known, "categories": categories,
                "unknown_samples": samples - known, "lock_wait_ms": None}})

    add_query(None, "deadline", "sampled_no_lock" if sampler == "live" and not lock else "unknown")
    error = None
    stage_rows = []
    for index, name in enumerate(sorted(stages), start=1):
        start = clock
        add_query(index, "other")
        own = queries[-1]
        stage_rows.append({"id": index, "name": name, "parent": None, "start_ms": start, "end_ms": clock,
            "root_remaining_start_ms": root - start, "root_remaining_end_ms": root - clock, "error": None,
            "sql_count": 1, "incomplete_sql_count": 0, "deadline_sql_count": 0, **{f: own[f] for f in totals}})
    if lock:
        error = {"class": {"57014": "QueryCanceled", "55P03": "LockNotAvailable"}[sqlstate], "sqlstate": sqlstate}
        add_query(None, "other", "sampled_lock" if sampler == "live" else "unknown", after_ms + until_ms, error)
    if expired:
        add_query(None, "deadline", until=root + 1.0)
        error = {"class": "NativeParserConflict", "sqlstate": None}
    end = clock
    return {
        "id": op_id, "kind": kind, "phase": phase, "parent": parent, "start_ms": after_ms + 10.0, "end_ms": end,
        "root_remaining_end_ms": root - end, "queries": queries, "stages": stage_rows,
        "budgets": [{"class": BUDGET_CLASS_BY_KIND[kind], "init_start_ms": after_ms + 10.0, "init_end_ms": after_ms + 11.0,
            "initial_monotonic_deadline_ms": root, "monotonic_deadline_ms": root,
            "sql_deadline_shortened_ms": 0.0, "initial_sql_deadline_past_root_ms": -0.2}],
        "error": error, "parser_enqueue_attempted": enqueued, "parser_enqueue_completed": enqueued,
        "sql_count": len(queries), "incomplete_sql_count": 0,
        "deadline_sql_count": sum(q["category"] == "deadline" for q in queries),
        **{f: sum(q[f] for q in queries) for f in totals},
    }


@functools.cache
def _whole_tooling_file() -> tuple[tuple[str, str], ...]:
    """The identities a real whole-file receipt holds, from the runner's own collection."""
    collected = _collect_tooling_cases(sys.executable, ROOT, "unused")
    assert collected, "pytest could not collect this file"
    return tuple((c["classname"], c["name"]) for c in collected)


def _synthetic_operations(spec: dict, nodeid: str, *, fault_reached: str | None = None) -> list[dict]:
    contract = NODE_CONTRACTS[nodeid]
    if nodeid == BASELINE_4MS_ROLLBACK_NODE and fault_reached == "[]":
        return [_make_synthetic_operation(1, contract["kind"], delay_ms=spec["delay_ms"],
            sampler=spec["sampler"], stages=_ADMIT_STAGES, enqueued=False, expired=True)]
    return [_make_synthetic_operation(index, contract["kind"], delay_ms=spec["delay_ms"], sampler=spec["sampler"],
        stages=contract["stages"], lock=nodeid == _LOCK_WAIT_NODE,
        enqueued=bool(contract["stages"]) and contract["kind"] == "parser_admit", after_ms=1000.0 * (index - 1))
        for index in range(1, contract["operations"] + 1)]


def _write_synthetic_group(
    directory: Path,
    label: str,
    *,
    actual_label: str | None = None,
    head: str = "deadbeef",
    source: str | None = None,
    probe_sha256: str = "a" * 64,
    delay_ms: float | None = None,
    sampler: str | None = None,
    exit_code: int | None = 0,
    passed: int = 0,
    failed: int = 0,
    setup_error: int = 0,
    skipped: int = 0,
    teardown_error: int = 0,
    sampler_attempts: int | None = None,
    sampler_errors: list[dict] | None = None,
    sampler_mode: str | None = None,
    sampler_stopped: bool = True,
    receipt_delay_ms: float | None = None,
    receipt_sampler: str | None = None,
    receipt_sample_ms: float = MATRIX_SAMPLE_MS,
    exit_fields: dict | None = None,
    properties_by_node: dict[str, dict] | None = None,
    error_class_by_node: dict[str, str | None] | None = None,
    pg_server_version_num: int | None = 160009,
    run_id: str = "d" * 32,
    legacy: bool = False,
    extra_jsonl_field: dict | None = None,
    write_receipt: bool | None = None,
    write_session: bool = True,
    extra_session: bool = False,
    trailing_after_session: bool = False,
    session_exitstatus: int | None = None,
    session_phase_counts: dict | None = None,
    nodes: list[str] | tuple[str, ...] | None = None,
    cases_override: list[dict] | None = None,
    operations_by_node: dict[str, list[dict]] | None = None,
) -> None:
    spec = MATRIX_GROUP_BY_LABEL[label]
    variant, plugin = spec["variant"], spec["expects_plugin_receipt"]
    expected_source = {"baseline": BASELINE_SHA, "candidate": CANDIDATE_SHA}.get(variant, head)
    resolved_delay = spec["delay_ms"] if delay_ms is None else delay_ms
    resolved_sampler = spec["sampler"] if sampler is None else sampler
    if label == "tooling":  # always the whole file; `passed` is whatever did not end otherwise
        passed = len(_whole_tooling_file()) - failed - setup_error - skipped
        tooling_cases = [{"classname": classname, "name": name} for classname, name in _whole_tooling_file()]
        exit_fields = {"collected_cases": tooling_cases, **(exit_fields or {})}
    outcomes = ["passed"] * passed + ["failure"] * failed + ["setup_error"] * setup_error + ["skipped"] * skipped
    if label == "tooling":
        cases_override = cases_override or [
            {**case, "outcome": outcome, "properties": {}} for case, outcome in zip(tooling_cases, outcomes, strict=True)]
    selected_nodes = list(spec["expected_nodes"] or () if nodes is None else nodes)
    outcomes += ["passed"] * (len(selected_nodes) - len(outcomes))

    cases = []
    for idx, nodeid in enumerate(selected_nodes):
        fault = _fault_properties(spec, nodeid)
        if not fault or outcomes[idx] in ("setup_error", "skipped"):
            properties = {}
        elif nodeid == BASELINE_4MS_ROLLBACK_NODE and outcomes[idx] == "failure":
            properties = {
                "baseline_fault_reached": "[]",
                "baseline_raised_class": "NativeParserConflict",
                "baseline_raised_is_deadline": "True",
                "baseline_rollback_unchanged": "True",
            }
        else:
            properties = {
                fault[0]: '["audit"]' if nodeid == ROOT_REGRESSION_NODES[5] else '["key_after_enqueue"]',
                fault[1]: "True",
            }
        resolved_props = (properties_by_node or {}).get(nodeid, properties)
        case = {"classname": _expected_junit_classname(nodeid), "name": nodeid.split("::", 1)[-1],
            "outcome": outcomes[idx], "properties": resolved_props}
        if outcomes[idx] == "setup_error":
            case["error_phase"] = "teardown" if teardown_error and idx == len(selected_nodes) - 1 else "setup"
        if error_class_by_node and nodeid in error_class_by_node:
            if error_class_by_node[nodeid] is not None:
                case["error_class"] = error_class_by_node[nodeid]
        elif nodeid == BASELINE_4MS_ROLLBACK_NODE and outcomes[idx] == "failure":
            case["error_class"] = "NativeParserConflict"
        cases.append(case)
    exit_record = {
        "label": label if actual_label is None else actual_label,
        "head": head,
        "source": expected_source if source is None else source,
        "source_tree": SYNTHETIC_TREES[f"tree_{variant}"],
        "source_verified_before": True,
        "source_verified_after": True,
        "probe_sha256": probe_sha256,
        "tooling_test_sha256": "b" * 64 if variant == "submission" else None,
        "rollback_harness_sha256": "c" * 64 if label == "baseline-4ms-rollback" else None,
        "niceness": 0,
        "delay_ms": resolved_delay,
        "sample_ms": MATRIX_SAMPLE_MS if plugin else None,
        "sampler": resolved_sampler,
        "exit_code": exit_code,
        "elapsed_seconds": 1.0,
        "waited_for_quiet_seconds": 0.0,
        "host_cpu_busy_percent": 20.0,
        "cpu_pressure_some_percent": 5.0,
        "load_before": [1.0, 1.0, 1.0],
        "load_after": [1.0, 1.0, 1.0],
        "node_refs": _expected_node_refs_for_spec(spec),
        "counts": {"passed": passed, "failure": failed, "setup_error": setup_error, "skipped": skipped},
        "cases": cases if cases_override is None else cases_override,
        "receipt_rejected_fields": [],
    }

    def write_exit(content: bytes | None) -> None:
        if legacy:  # before run IDs: at most the preflight's version, as if it were the group's own
            exit_record["pg_server_version_num"] = pg_server_version_num
        else:
            observed = any(row["type"] == "test" and row["operations"] for row in rows) if content else False
            exit_record.update(run_id=run_id, pg_server_version_num=pg_server_version_num if observed else None,
                receipt_sha256=hashlib.sha256(content).hexdigest() if content else None)
        exit_record.update(exit_fields or {})
        kept = {key: value for key, value in exit_record.items() if value is not ...}  # ... leaves a field out
        (directory / f"{label}-exit.json").write_text(json.dumps(kept), encoding="utf-8")

    if not (plugin if write_receipt is None else write_receipt):
        write_exit(None)
        return

    phase_rows, test_rows = [], []
    r_sampler = receipt_sampler or (resolved_sampler if plugin else "live")
    default_errors = [{"class": "RuntimeError", "sqlstate": None}] if r_sampler == "fail" else []
    for idx, nodeid in enumerate(selected_nodes):
        ref = _node_ref(nodeid)
        phases = {
            "setup_error": [("setup", "failed"), ("teardown", "passed")],
            "skipped": [("setup", "skipped"), ("teardown", "passed")],
            "failure": [("setup", "passed"), ("call", "failed"), ("teardown", "passed")],
            "passed": [("setup", "passed"), ("call", "passed"), ("teardown", "passed")],
        }[outcomes[idx]]
        if outcomes[idx] == "setup_error" and teardown_error and idx == len(selected_nodes) - 1:
            phases = [("setup", "passed"), ("call", "passed"), ("teardown", "failed")]
        phase_rows += [{"type": "phase", "node_ref": ref, "phase": phase, "outcome": outcome, "duration_ms": 1.0}
            for phase, outcome in phases]
        operations = (operations_by_node or {}).get(nodeid)
        if operations is None:
            operations = (
                _synthetic_operations(
                    spec, nodeid, fault_reached=cases[idx]["properties"].get("baseline_fault_reached")
                )
                if any(p == "call" for p, _ in phases)
                else []
            )
        queries = [query for op in operations for query in op["queries"]]
        test_rows.append({
            "type": "test",
            "node_ref": ref,
            "settings": {"delay_ms": resolved_delay if receipt_delay_ms is None else receipt_delay_ms,
                "sample_ms": receipt_sample_ms, "sampler": r_sampler},
            **({} if legacy else {"connections": [{"connection": connection, "server_version_num": pg_server_version_num}
                for connection in sorted({1, *(q["connection"] for q in queries)})] if operations else []}),
            "operations": operations,
            "sampler": {
                "mode": sampler_mode or r_sampler,
                "attempts": sampler_attempts if sampler_attempts is not None else 0 if r_sampler == "off" else max(
                    1, sum(query["wait"]["samples"] for query in queries)),
                "query_ms": 0.0,
                "stopped": sampler_stopped,
                "errors": default_errors if sampler_errors is None else sampler_errors,
            },
            **(extra_jsonl_field if idx == 0 and extra_jsonl_field else {}),
        })
    rows = ([] if legacy else [{"type": "run", "run_id": run_id}]) + phase_rows + test_rows
    if write_session:
        session = {"type": "session", "exitstatus": exit_code if session_exitstatus is None else session_exitstatus,
            "phase_counts": session_phase_counts or dict(Counter(f"{r['phase']}:{r['outcome']}" for r in phase_rows))}
        rows += [session] * (2 if extra_session else 1)
        if trailing_after_session:
            rows.append({**phase_rows[-1]})
    content = "".join(json.dumps(row) + "\n" for row in rows).encode()
    (directory / f"{label}.jsonl").write_bytes(content)
    write_exit(content)


def _summarize_one(directory: Path, label: str, **group) -> dict:
    """Write and summarize one synthetic group; every node is called unless told otherwise."""
    _write_synthetic_meta(directory, run_scope="partial", selected_labels=[label])
    group.setdefault("passed", len(MATRIX_GROUP_BY_LABEL[label]["expected_nodes"] or (0,)))
    _write_synthetic_group(directory, label, **group)
    return summarize_matrix_run(directory)


RAW_LEAKS = ("oday_native_parser_p_123", "backend-pid-4242", "db-host.internal", "hunter2-password",
    "raw exception detail")


def _raw_junit(*cases: str) -> bytes:
    return ('<testsuites><testsuite name="pytest" hostname="db-host.internal">' + "".join(cases)
        + "</testsuite></testsuites>").encode()


def test_matrix_junit_is_reduced_to_allowlisted_fields_including_teardown_and_connection_failures():
    properties = {
        "parser_engineering_database": '{"name": "oday_native_parser_p_123", "oid": 99}',
        "parser_normal_close_observations": '[{"sessions": [["backend-pid-4242", "client backend", "active"]]}]',
        "parser_normal_close_drain_seconds": "0.123",
        "baseline_fault_reached": "[]",
        "baseline_raised_class": "postgresql://u:hunter2-password@db-host.internal",
        "baseline_rollback_unchanged": "True",
        "parser_admission_fault_reached": '["raw exception detail"]',
        "parser_admission_lock_wait": json.dumps({"duration_ms": 744.5, "sqlstate": "57014",
            "dsn": "postgresql://u:hunter2-password@db-host.internal", "pid": "backend-pid-4242"}),
    }
    case = ET.Element("testcase", classname="tests.integration.test_x", name="test_a[key_after_enqueue]")
    holder = ET.SubElement(case, "properties")
    for name, value in properties.items():
        ET.SubElement(holder, "property", name=name, value=value)
    cases, counts, sensitive = _parse_junit(_raw_junit(
        ET.tostring(case, encoding="unicode"),
        '<testcase classname="tests.x" name="test_teardown"><error message="failed on teardown with '
        '&quot;AssertionError: backend-pid-4242&quot;">raw exception detail</error></testcase>',
        '<testcase classname="tests.x" name="test_setup"><error message="failed on setup with '
        '&quot;psycopg.errors.ObjectInUse: raw exception detail&quot;"/></testcase>',
        '<testcase classname="tests.x" name="test_assert"><failure message="assert \'raw exception detail\' == 1"/></testcase>',
        '<testcase classname="tests.x" name="test_skip"><skipped message="INTAKE_TEST_DATABASE_URL unreachable: '
        'connection to server at db-host.internal failed"/></testcase>',
        '<testcase classname="tests.x" name="test_p[postgresql://db-host.internal]"/>',
    ))
    assert counts == {"passed": 2, "failure": 1, "setup_error": 2, "skipped": 1}
    assert cases[0]["properties"] == {"baseline_fault_reached": "[]", "baseline_rollback_unchanged": "True",
        "parser_admission_lock_wait": {"duration_ms": 744.5, "sqlstate": "57014"}}
    assert (cases[1]["error_phase"], cases[1]["error_class"]) == ("teardown", "AssertionError")
    assert (cases[2]["error_phase"], cases[2]["error_class"]) == ("setup", "ObjectInUse")
    assert cases[3]["error_class"] == "AssertionError"
    assert [c["elements"] for c in cases] == [[], ["teardown_error"], ["setup_error"], ["failure"], ["skipped"], []]
    assert cases[4]["skip_category"] == "database_unreachable"
    assert cases[5]["classname"] == "unlisted" and cases[5]["name"].startswith("test_unlisted_")
    assert not any(leak in json.dumps(cases) for leak in RAW_LEAKS)
    assert list(sensitive.values()) == ["oday_native_parser_p_123"]  # used by the audit, never written
    assert _parse_junit(b"") is None


def test_matrix_audit_covers_every_file_and_refuses_unlisted_fields(tmp_path):
    clean = _summarize_one(tmp_path / "clean", "candidate-controls", exit_code=1, passed=2, failed=1)
    assert clean["audit"] == {"budget_violations": 0, "sql_deadline_violations": 0, "boundary_violations": 0,
        "rollback_violations": 0, "sampler_stop_failures": 0, "meta_errors": [], "forbidden_hits": []}
    assert clean["runs"][0]["exit_code"] == 1

    # Every output kind the previous runner wrote raw is now an audit failure.
    label = "candidate-unloaded"
    for name, content in ((f"{label}.xml", "<x/>"), (f"{label}.log", "ok"), ("nested/raw.txt", "ok")):
        directory = tmp_path / name.replace("/", "-")
        (directory / name).parent.mkdir(parents=True)
        (directory / name).write_text(content, encoding="utf-8")
        summary = _summarize_one(directory, label)
        assert [hit["token"] for hit in summary["audit"]["forbidden_hits"]] == ["unlisted_artifact"]
        assert summary["sampling_completeness"]["selected_scope_complete"] is False
    raw_case = [{"classname": _expected_junit_classname(n), "name": n.split("::", 1)[-1], "outcome": "passed",
        "properties": {"parser_engineering_database": RAW_LEAKS[0]}} for n in MATRIX_NODES]
    summary = _summarize_one(tmp_path / "raw-property", label, cases_override=raw_case)
    tokens = {hit["token"] for hit in summary["audit"]["forbidden_hits"]}
    assert {"oday_native_parser_", "parser_engineering_database"} <= tokens
    assert RAW_LEAKS[0] not in json.dumps(summary)
    meta_dir = tmp_path / "meta"
    meta = _write_synthetic_meta(meta_dir, run_scope="partial", selected_labels=[label])
    (meta_dir / "run-meta.json").write_text(json.dumps({**meta, "dsn": RAW_LEAKS[3]}), encoding="utf-8")
    _write_synthetic_group(meta_dir, label, passed=3)
    summary = summarize_matrix_run(meta_dir, sensitive={"dsn": RAW_LEAKS[3]})
    assert {"file": "run-meta.json", "token": "dsn"} in summary["audit"]["forbidden_hits"]
    assert RAW_LEAKS[3] not in json.dumps(summary) and "dsn" not in summary
    with pytest.raises(RuntimeError, match="Refusing to persist unlisted fields"):
        _write_json(tmp_path / "refused.json", {**meta, "dsn": RAW_LEAKS[3]}, META_SCHEMA)
    assert not (tmp_path / "refused.json").exists()


def _commit_matrix_repository(repo: Path, monkeypatch, product_tests: str = "", extra: dict[str, str] | None = None) -> None:
    """A tiny repository holding the ACTUAL probe/tool bytes and stand-in product files."""
    files = {
        PROBE_PATH: (ROOT / PROBE_PATH).read_bytes(),
        TOOLING_TARGET_NODE: (ROOT / TOOLING_TARGET_NODE).read_bytes(),
        "pyproject.toml": b"[tool.pytest.ini_options]\npythonpath = ['.']\n",
        "tests/conftest.py": b"",
        "modules/listing/application/native_intake_parser.py": b"",
        "shared/infrastructure/persistence/postgresql.py": b"",
        **{path: product_tests.encode() for path in {n.split("::")[0] for n in MATRIX_NODES}},
        **{path: content.encode() for path, content in (extra or {}).items()},
    }
    for path in list(files):
        files.update({f"{parent}/__init__.py": b"" for parent in Path(path).parents if str(parent) != "."})
    for path, content in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(content)

    def commit(version):
        (repo / "product.txt").write_text(version, encoding="utf-8")
        _git(repo, "add", "--all")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "--quiet", "--no-verify", "-m", version)
        return _git(repo, "rev-parse", "HEAD").decode().strip()

    _git(repo, "init", "--quiet")
    for constant, version in (("BASELINE_SHA", "baseline"), ("CANDIDATE_SHA", "candidate")):
        monkeypatch.setattr(sys.modules[__name__], constant, commit(version))
    commit("submission")


def test_matrix_sources_are_fresh_exact_commits_and_reject_substitution(tmp_path, monkeypatch):
    repo, archives = tmp_path / "repo", tmp_path / "archives"
    _commit_matrix_repository(repo, monkeypatch)
    prepared = prepare_matrix_archives(repo, archives)
    sources = prepared["sources"]
    assert {v: (s.root / "product.txt").read_text() for v, s in sources.items()} == {
        "submission": "submission", "baseline": "baseline", "candidate": "candidate"}
    assert [s.sha for s in sources.values()] == [prepared["head"], BASELINE_SHA, CANDIDATE_SHA]
    assert len({s.tree for s in sources.values()}) == 3
    assert {_file_sha256(s.root / PROBE_PATH) for s in sources.values()} == {prepared["probe_sha256"]}
    # An earlier directory is never reused, even when it is currently intact.
    with pytest.raises(SystemExit, match="Refusing to reuse existing archive directory"):
        prepare_matrix_archives(repo, archives)

    baseline, candidate = sources["baseline"], sources["candidate"]
    product = baseline.root / "product.txt"
    before = product.stat()
    product.write_text("tampered", encoding="utf-8")  # same size, restored mtime
    os.utime(product, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert baseline.differences() == ["product.txt"]
    args = argparse.Namespace(python=sys.executable, dsn="unused", max_cpu_psi=None, wait_quiet_seconds=0)
    with pytest.raises(SystemExit, match="no longer matches its commit"):
        _run_matrix_group(MATRIX_GROUP_BY_LABEL["baseline-0ms"], prepared, tmp_path, args, {})
    product.write_text("baseline", encoding="utf-8")
    assert baseline.differences() == []
    (baseline.root / "conftest.py").write_text("", encoding="utf-8")
    product.unlink()
    assert baseline.differences() == ["conftest.py", "product.txt"]
    baseline.root.rename(archives / "held")
    candidate.root.rename(archives / "baseline")
    (archives / "held").rename(archives / "candidate")
    assert "product.txt" in baseline.differences() and "product.txt" in candidate.differences()

    for path in (PROBE_PATH, TOOLING_TARGET_NODE):
        committed = (repo / path).read_bytes()
        (repo / path).write_bytes(committed + b"\n# uncommitted\n")
        with pytest.raises(SystemExit, match="uncommitted or different matrix tool"):
            prepare_matrix_archives(repo, tmp_path / "uncommitted")
        (repo / path).write_bytes(committed)
    # A committed tool that is not the one running is refused as well.
    (repo / PROBE_PATH).write_bytes(b"# other probe\n")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--quiet", "--no-verify", "-am", "other")
    with pytest.raises(SystemExit, match="uncommitted or different matrix tool"):
        prepare_matrix_archives(repo, tmp_path / "other")
    assert not (tmp_path / "uncommitted").exists() and not (tmp_path / "other").exists()


STAND_IN_PRODUCT_TESTS = '''
import json, pytest
# Every teardown fails as well, so moving the failed call to another node changes no total.
FAILED_CALL = {"call_and_teardown_failure": "changed_replay", "failed_call_moved": "key_after_enqueue"}.get(MODE)
def admit(): pass
@pytest.fixture
def outer(request):  # ends last, whatever became of the setup or call after it
    yield
    if MODE in ("mixed_ends", "teardown_skip") and "disabled" in request.node.name:
        pytest.skip("raw exception detail")
    assert MODE != "mixed_ends" and FAILED_CALL is None, "raw exception detail"
    assert MODE != "double_error" or "disabled" not in request.node.name, "raw exception detail"
@pytest.fixture
def case(record_property, outer, request):
    if MODE == "mixed_ends" and "key_after" in request.node.name:
        pytest.skip("raw exception detail")
    assert MODE != "mixed_ends" or "disabled" in request.node.name, "raw exception detail"
    assert MODE != "double_error" or "disabled" not in request.node.name, "raw exception detail"
    record_property("parser_engineering_database", json.dumps({"name": "oday_native_parser_p_123", "oid": 99}))
    if MODE == "connection_failure":
        pytest.skip("INTAKE_TEST_DATABASE_URL unreachable: raw exception detail db-host.internal hunter2-password")
    yield
    record_property("parser_normal_close_observations", json.dumps([{"sessions": [["backend-pid-4242"]]}]))
    print("backend-pid-4242 db-host.internal")
    assert MODE != "teardown_failure", "raw exception detail backend-pid-4242"
@pytest.mark.parametrize("fault", ["key_after_enqueue"])
def test_admission_writes_roll_back_together_when_final_authority_or_audit_is_lost(case, record_property, fault):
    record_property("parser_admission_fault_reached", json.dumps([fault]))
    record_property("parser_admission_fault_rollback_unchanged", True)
    admit()
    assert FAILED_CALL != fault, "raw exception detail"
@pytest.mark.parametrize("defect", ["changed_replay"])
def test_closed_human_input_and_exact_replay_intent(case, defect):
    if FAILED_CALL == defect or MODE == "call_failure":
        raise ValueError("raw exception detail")
@pytest.mark.parametrize("value", [None], ids=["disabled-True"])
def test_request_and_replay_require_both_current_human_and_current_manual_source(case, value): pass
'''


# Per mode: exit code, testcases (passed, failure, setup_error, skipped), then with the probe and without it: how each call
# ended, (effective calls, setup errors, teardown errors), every other reason, and each control's reason.
NOT_PASSED, SAMPLER_OFF = "original_test_not_passed_without_probe", "sampler_off_not_observed"
REAL_PYTEST_ENDS = {
    "normal": (0, (3, 0, 0, 0), None, (["passed"] * 3, (3, 0, 0), [], [None] * 3)),
    # JUnit writes the passed call's skipped teardown as it writes a skipped setup.
    "teardown_skip": (0, (2, 0, 0, 1),
        (["passed"] * 3, (3, 0, 0), ["skipped_cases:1"], [SAMPLER_OFF] * 3),
        (["passed", "passed", None], (UNKNOWN, 0, 0), ["skipped_cases:1", "calls_unknown:1"], [None, None, "call_unknown"])),
    "connection_failure": (0, (0, 0, 0, 3),
        ([None] * 3, (0, 0, 0), ["no_effective_calls", "skipped_cases:3", "partial_calls:0/3"], ["not_called"] * 3),
        ([None] * 3, (UNKNOWN, 0, 0), ["skipped_cases:3", "calls_unknown:3"], ["call_unknown"] * 3)),
    # Both ends of one node failed: one testcase, two errors.
    "double_error": (1, (2, 0, 1, 0),
        (["passed", "passed", None], (2, 1, 1), ["setup_errors:1", "teardown_errors:1", "partial_calls:2/3"],
            [SAMPLER_OFF, SAMPLER_OFF, "not_called"]),
        (["passed", "passed", None], (2, 1, 1), ["setup_errors:1", "teardown_errors:1", "partial_calls:2/3"],
            [None, None, "not_called"])),
    # Skipped setup and failed teardown, both failed, passed call and skipped teardown.
    "mixed_ends": (1, (0, 0, 2, 1),
        ([None, None, "passed"], (1, 1, 2), ["setup_errors:1", "teardown_errors:2", "skipped_cases:1", "partial_calls:1/3"],
            ["not_called", "not_called", SAMPLER_OFF]),
        ([None] * 3, (UNKNOWN, 1, 2), ["setup_errors:1", "teardown_errors:2", "skipped_cases:1", "calls_unknown:2"],
            ["call_unknown", "not_called", "call_unknown"])),
    "call_failure": (1, (2, 1, 0, 0), None, (["passed", "failed", "passed"], (3, 0, 0), [], [None, NOT_PASSED, None])),
    "teardown_failure": (1, (0, 0, 3, 0), None,
        ([None] * 3, (3, 0, 3), ["teardown_errors:3", "calls_unknown:3"], ["call_unknown"] * 3)),
    # A failed call whose teardown fails too is two testcases; without the probe only JUnit has that call.
    "call_and_teardown_failure": (1, (0, 1, 3, 0), None,
        ([None, "failed", None], (3, 0, 3), ["teardown_errors:3", "calls_unknown:2"],
            ["call_unknown", NOT_PASSED, "call_unknown"])),
}


@pytest.mark.parametrize("mode,label", [(mode, label) for mode, (_, _, *read) in REAL_PYTEST_ENDS.items()
    for label, expected in zip(("candidate-sampler-off", "candidate-unloaded"), read, strict=True) if expected])
def test_matrix_cli_runs_real_pytest_from_relative_paths_without_raw_output(
        tmp_path, monkeypatch, capsys, mode, label):
    repo, caller = tmp_path / "repo", tmp_path / "caller"
    probed = label != "candidate-unloaded"
    exit_code, testcases, with_probe, without = REAL_PYTEST_ENDS[mode]
    counts = dict(zip(_OUTCOMES, testcases, strict=True))
    calls, stages, reasons, controls = with_probe if probed else without
    _commit_matrix_repository(repo, monkeypatch, f"MODE = {mode!r}\n" + STAND_IN_PRODUCT_TESTS, _stand_in_product_classes())
    caller.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")  # ambient options must not alter a group
    monkeypatch.setattr(sys.modules[__name__], "_postgresql_preflight", lambda *_: {"server_version_num": 160009})
    rc = run_matrix_cli(["--output-dir", "out", "--archive-root", "archives", "--repo", "../repo",
        "--dsn", "postgresql://u:hunter2-password@db-host.internal/x", label])
    out = caller / "out"
    assert sorted(p.name for p in out.iterdir()) == [
        f"{label}-exit.json", *[f"{label}.jsonl"] * probed, "deidentified-summary.json", "run-meta.json"]
    persisted = "".join(p.read_text(encoding="utf-8") for p in out.iterdir()) + capsys.readouterr().out
    assert not any(leak in persisted for leak in (*RAW_LEAKS, str(tmp_path), os.uname().nodename))
    record = json.loads((out / f"{label}-exit.json").read_text(encoding="utf-8"))
    summary = json.loads((out / SUMMARY_NAME).read_text(encoding="utf-8"))
    assert (record["exit_code"], record["counts"], record["source"]) == (exit_code, counts, CANDIDATE_SHA)
    assert record["source_verified_before"] is record["source_verified_after"] is True
    assert summary["audit"]["forbidden_hits"] == []
    run = summary["runs"][0]
    sampling = run["sampling"]
    # Every node once, whatever number of its phases went wrong; a call only as far as its evidence goes.
    assert [n["call_outcome"] for n in run["nodes"]] == calls
    assert (sampling["effective_calls"], sampling["setup_errors"], sampling["teardown_errors"]) == stages
    # Beside a lone teardown error the testcase of a failed call may be lost, as far as JUnit alone can tell.
    hidden = {"failure": UNKNOWN} if not probed and mode in ("teardown_failure", "call_and_teardown_failure") else {}
    assert [run["test_exit"][k] for k in ("passed", "failed", "setup_error", "skipped")] == list({**counts, **hidden}.values())
    assert sampling["skipped"] == counts["skipped"] and run["test_exit"]["exit_code"] == exit_code
    # The stand-in product runs no SQL, so with the probe its called nodes also lack measurements, each named after its node.
    nodes = tuple(f":{n['node']}" for n in run["nodes"])
    assert [r for r in sampling["reasons"] if not r.endswith(nodes)] == reasons
    assert [c["reasons"] for c in summary["controls"]] == [[] if r is None else [r] for r in controls]
    assert [c["established"] for c in summary["controls"]] == [r is None for r in controls]
    assert rc == (0 if not reasons and not any(controls) else 1)
    if mode == "call_and_teardown_failure":
        assert [n["case_error_class"] for n in run["nodes"]] == ["AssertionError", "ValueError", "AssertionError"]
    # What pytest itself wrote for one execution never contradicts that execution's phases.
    assert summary["runs"][0]["run_binding"]["trust"] == ("bound" if probed else "single_only")
    assert not list(caller.rglob("*.xml")) and not list(caller.rglob("*.log"))


def test_matrix_preflight_failure_keeps_a_classified_receipt_without_connection_details(
        tmp_path, monkeypatch, capsys):
    source = SimpleNamespace(root=ROOT)
    monkeypatch.setattr(sys.modules[__name__], "prepare_matrix_archives", lambda *_: {"sources": {"submission": source}})
    rc = run_matrix_cli(["--output-dir", str(tmp_path / "out"), "--archive-root", str(tmp_path / "archives"),
        "--dsn", "postgresql://user:hunter2-password@127.0.0.1:1/x", "candidate-unloaded"])
    assert rc == 1
    failure = json.loads((tmp_path / "out/preflight-failure.json").read_text(encoding="utf-8"))
    assert failure == {"stage": "postgresql_connect", "error_class": "OperationalError", "sqlstate": None,
        "server_version_num": None}
    captured = capsys.readouterr()
    assert "hunter2-password" not in captured.out + captured.err and "127.0.0.1" not in captured.out + captured.err


def _edited(label: str, nodeid: str, edit) -> dict:
    operations = _synthetic_operations(MATRIX_GROUP_BY_LABEL[label], nodeid)
    edit(operations)
    return {"operations_by_node": {nodeid: operations}}


def _drop_sql(ops):
    ops[0].update(queries=[], stages=[{**s, "sql_count": 0, "execute_ms": 0.0} for s in ops[0]["stages"]],
        sql_count=0, deadline_sql_count=0, execute_ms=0.0)


@pytest.mark.parametrize("label,nodeid,edit,reason", [
    ("baseline-0ms", MATRIX_NODES[0], _drop_sql, "no_sql"),
    ("candidate-0ms", MATRIX_NODES[1], lambda ops: ops[1].update(budgets=[]), "missing_root_budget"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0]["budgets"][0].update({"class": "Other"}), "missing_root_budget"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0]["budgets"][0].update(sql_deadline_shortened_ms=None),
        "missing_sql_deadline"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0].update(sql_count=99), "sql_totals_mismatch"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0]["queries"][1].update(end_ms=None), "incomplete_sql"),
    ("candidate-2ms", MATRIX_NODES[0], lambda ops: ops[0]["queries"][1].update(injected_ms=0.0), "injection_mismatch"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0]["stages"].pop(), "missing_stage_without_deadline_evidence"),
    ("candidate-0ms", MATRIX_NODES[1], lambda ops: ops.pop(), "missing_stage_without_deadline_evidence"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0]["queries"][0]["wait"].update(status="sampled_lock"),
        "wait_not_supported_by_samples"),
    ("candidate-0ms", MATRIX_NODES[0], lambda ops: ops[0].update(parser_enqueue_completed=False),
        "fault_reached_without_enqueue"),
    ("sampling-failure", _LOCK_WAIT_NODE, lambda ops: ops[0]["queries"][0]["wait"].update(
        status="sampled_no_lock", known_samples=1, unknown_samples=0, categories={"no_wait_observed": 1}),
        "unknown_wait_promoted"),
])
def test_matrix_summary_rejects_missing_or_inconsistent_measurements(tmp_path, label, nodeid, edit, reason):
    summary = _summarize_one(tmp_path, label, **_edited(label, nodeid, edit))
    assert f"{reason}:{nodeid.split('::')[-1]}" in summary["runs"][0]["sampling"]["reasons"]
    assert summary["test_exit_summary"]["all_zero"] is True  # the original exit stays separate
    assert summary["sampling_completeness"]["measurement_complete"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


@pytest.mark.parametrize("change,counter", [
    ({"monotonic_deadline_ms": 5760.0}, "budget_violations"),
    ({"initial_monotonic_deadline_ms": 5760.0, "monotonic_deadline_ms": 5760.0}, "budget_violations"),
    ({"sql_deadline_shortened_ms": -5000.0}, "sql_deadline_violations"),
    ({"initial_sql_deadline_past_root_ms": 5000.0}, "sql_deadline_violations"),
])
def test_matrix_summary_audits_both_deadlines(tmp_path, change, counter):
    summary = _summarize_one(tmp_path, "baseline-0ms",
        **_edited("baseline-0ms", MATRIX_NODES[0], lambda ops: ops[0]["budgets"][0].update(change)))
    assert summary["audit"][counter] == 1
    assert summary["sampling_completeness"]["audit_clean"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


@pytest.mark.parametrize("nodeid,change", [
    *((MATRIX_NODES[0], {"lock": True, "sqlstate": sqlstate, **change}) for sqlstate in ("57014", "55P03")
        for change in ({"until_ms": 761.4}, {"until_ms": 759.0}, {"until_ms": 761.4, "shortened": 500.0})),
    (MATRIX_NODES[0], {"expired": True}),  # a conflict nobody read, after a SQL which ended late
    (MATRIX_NODES[1], {"http_status": 409}),  # as kept: a 409, its last SQL late, and no failed SQL
])
def test_matrix_summary_excuses_unreached_stages_only_with_direct_deadline_evidence(tmp_path, nodeid, change):
    kind, status = NODE_CONTRACTS[nodeid]["kind"], change.get("http_status")
    early = _make_synthetic_operation(1, kind, delay_ms=4, stages=_CLEARANCE_STAGES,
        **({"expired": True} if status else {k: v for k, v in change.items() if k != "shortened"}))
    early["budgets"][0]["sql_deadline_shortened_ms"] = change.get("shortened", 0.0)
    if status:
        early.update(http_status=status, error=None)
    summary = _summarize_one(tmp_path / "unknown", "baseline-4ms", exit_code=1, passed=0, failed=3,
        operations_by_node={nodeid: [early]})
    run, name = summary["runs"][0], nodeid.split("::")[-1]
    cell = next(c for c in summary["matrix_cells"] if c["node"] == name)
    assert cell["deadline_reached"] == UNKNOWN
    assert cell["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": change.get("sqlstate")}
    assert ("operation_2" if status else "NativeIntakeParserOwner._confirm") in cell["not_reached"]
    assert run["sampling"]["reasons"] == [f"missing_stage_without_deadline_evidence:{name}"]
    assert run["exit_code"] == 1 and cell["parser_enqueue_completed"] is False
    assert cell["rollback"] == "not_observed"  # the b0c38536 node stops before its own comparison
    # The same stage is excused where the test itself compared the message of the root's refusal.
    run = _summarize_one(tmp_path / "proven", "baseline-4ms-rollback", exit_code=1, passed=0, failed=1)["runs"][0]
    assert run["nodes"][0]["not_reached"] == ["NativeIntakeParserOwner._confirm"] and run["sampling"]["reasons"] == []
    assert run["nodes"][0]["expiry"]["evidence"] == "root_conflict_received_by_test"


def _lock_and_refusal_on_two_sqls() -> dict:
    """One SQL waited for a lock and went on; the other one was cancelled, without a Lock sample."""
    op = _make_synthetic_operation(1, "parser_admit", lock=True)
    first, last = op["queries"]
    first["wait"], last["wait"] = last["wait"], first["wait"]
    return op


@pytest.mark.parametrize("shortened", [0.0, 161.692, None])  # a source approval's earlier SQL deadline, or none recorded
@pytest.mark.parametrize("until_ms", [300.0, 759.0, 761.4])
@pytest.mark.parametrize("sqlstate", ["57014", "55P03"])
def test_matrix_lock_wait_control_does_not_say_what_cancelled_the_sql(tmp_path, sqlstate, until_ms, shortened):
    """Cancelled at 300 ms and returned at 761.4 reads exactly like the root's own expiry, so neither is claimed."""
    op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=until_ms)
    op["budgets"][0]["sql_deadline_shortened_ms"] = shortened
    summary = _summarize_one(tmp_path, "candidate-controls", operations_by_node={_LOCK_WAIT_NODE: [op]})
    run = summary["runs"][0]
    node, seen = run["nodes"][1], run["operations"][0]
    assert node["control"] == {"name": "lock_wait", "established": True, "reasons": []}
    assert node["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": sqlstate}
    assert node["deadline_reached"] == UNKNOWN and node["rollback"] == "asserted_by_original_test"
    # The wait, the SQLSTATE and the time are each kept as they were observed.
    assert node["waits"]["sampled_lock"] == 1 and seen["query_errors"] == [op["error"]]
    assert seen["longest_execute"] == {"execute_ms": round(until_ms - 12.0, 2), "wait": "sampled_lock",
        "lock_wait_ms": None, "error": op["error"]}
    assert seen["root_remaining_end_ms"] == round(760.0 - until_ms, 2)
    # Without the original test's own comparison the wait alone proves no rollback.
    summary = _summarize_one(tmp_path / "failed", "candidate-controls", exit_code=1, passed=2, failed=1,
        cases_override=None, nodes=[CONTROL_NODES[0], _PURE_RETURN_NODE, _LOCK_WAIT_NODE],
        operations_by_node={_LOCK_WAIT_NODE: [op]})
    control = next(c for c in summary["controls"] if c["name"] == "lock_wait")
    assert (control["established"], control["reasons"]) == (False, ["original_rollback_assertion_not_passed"])


@pytest.mark.parametrize("sqlstate", ["57014", "55P03"])
def test_matrix_wait_controls_need_samples_which_the_probe_can_have_taken(tmp_path, sqlstate):
    """The SQL of each control keeps its status in all of these; only samples which the probe can write decide."""
    unsupported, off = ["wait_not_supported_by_samples"], {"sampler_stopped": False}
    for control, name, change, sampler, established in (
        ("lock_wait", "lock", {}, {}, True),
        ("lock_wait", "lock-and-unknown", {"samples": 2, "unknown_samples": 1}, {}, True),
        ("lock_wait", "only-unknown", {"known_samples": 0, "categories": {}, "unknown_samples": 1}, {}, False),
        ("lock_wait", "another-wait", {"categories": {"IO": 1}}, {}, False),
        ("lock_wait", "no-sample", {"samples": 0, "known_samples": 0, "categories": {}}, {}, False),
        ("lock_wait", "unaccounted", {"samples": 3}, {}, False),
        ("lock_wait", "uncounted", {"samples": 2, "known_samples": 2}, {}, False),
        ("lock_wait", "cancelled-out", {"known_samples": 0, "categories": {"Lock": 1, "IO": -1}, "unknown_samples": 1}, {}, False),
        ("lock_wait", "negative-unknown", {"known_samples": 2, "categories": {"Lock": 2}, "unknown_samples": -1}, {}, False),
        ("lock_wait", "unknown-beside-lock", {"samples": 2, "known_samples": 2, "categories": {"Lock": 1, "unknown": 1}}, {}, False),
        ("lock_wait", "more-than-taken", {"samples": 17, "known_samples": 17, "categories": {"Lock": 17}}, {}, False),
        ("lock_wait", "lock-not-stopped", {}, off, False),
        ("no_lock", "known", {}, {}, True),
        ("no_lock", "unknown-as-known", {"categories": {"unknown": 1}}, {}, False),
        ("no_lock", "cancelled-out-too", {"categories": {"no_wait_observed": 2, "IO": -1}}, {}, False),
        ("no_lock", "known-not-stopped", {}, off, False),
        ("no_lock", "fewer-attempts-than-sqls-apart", {}, {"sampler_attempts": 2}, False),
    ):
        refused = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        free = _synthetic_operations(MATRIX_GROUP_BY_LABEL["candidate-controls"], _PURE_RETURN_NODE)
        for query in refused["queries"][-1:] if control == "lock_wait" else [op["queries"][0] for op in free]:
            query["wait"].update(change)
        stuck = sampler is off
        summary = _summarize_one(tmp_path / name, "candidate-controls", **{"sampler_attempts": 16, **sampler},
            operations_by_node={_LOCK_WAIT_NODE: [refused], _PURE_RETURN_NODE: free})
        run = summary["runs"][0]
        node, other = run["nodes"][1:] if control == "lock_wait" else run["nodes"][:0:-1]
        reasons = ["sampler_not_stopped"] * stuck + (
            ["no_lock_sample_on_the_refused_sql"] if control == "lock_wait" else ["no_known_sample", *unsupported])
        assert node["control"] == {"name": control, "established": established, "reasons": [] if established else reasons}, name
        assert node["measurement_reasons"] == (
            [] if established else ["unknown_wait_promoted", *unsupported] if stuck else unsupported), name
        # Nor does any other field call such a wait known; the other control has its own samples, but the same sampler.
        assert set(node["waits"]) == ({"unknown", "sampled_lock" if control == "lock_wait" else "sampled_no_lock"}
            if established else {"unknown"}), name
        assert other["control"]["established"] is not stuck, name
        # Rollback, time and SQLSTATE are kept, and the cause stays unknown, either way.
        locked, longest = run["nodes"][1], run["operations"][0]["longest_execute"]
        assert locked["rollback"] == "asserted_by_original_test"
        assert locked["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": sqlstate}
        assert (longest["execute_ms"], longest["error"]) == (288.0, refused["error"])
        assert longest["wait"] == ("sampled_lock" if locked["control"]["established"] else "unknown"), name


@pytest.mark.parametrize("sqlstate", ["57014", "55P03"])
def test_matrix_lock_wait_control_needs_an_interval_which_one_sampler_can_have_seen(tmp_path, sqlstate):
    """The refused SQL has one Lock sample, and another SQL one of its own. Only when each ran, and where, decides."""
    other, lock, no_lock = (12.0, 20.0), (30.0, 300.0), {"status": "sampled_no_lock", "known_samples": 1,
        "unknown_samples": 0, "categories": {"no_wait_observed": 1}}
    for name, connection, first, last, attempts, wait, established in (
        ("apart", 1, other, lock, 2, {}, True),
        ("apart-one-attempt", 1, other, lock, 1, {}, False),
        ("apart-one-attempt-on-two-connections", 2, other, lock, 1, no_lock, False),
        # One attempt samples every SQL which runs then, but knows none of two on one connection.
        ("two-connections", 2, (12.0, 250.0), lock, 1, no_lock, True),
        ("covered-by-its-own-connection", 1, (12.0, 300.0), lock, 2, {}, False),
        ("partly-covered", 1, (12.0, 250.0), lock, 1, {}, False),
        ("partly-covered-two-attempts", 1, (12.0, 250.0), lock, 2, {}, True),
        ("partly-covered-both-known", 1, (12.0, 250.0), lock, 2, no_lock, True),
        ("partly-covered-both-known-one-attempt", 1, (12.0, 250.0), lock, 1, no_lock, False),
        ("touching-same-connection-one-attempt", 1, (12.0, 30.0), lock, 1, {}, False),
        ("touching-same-connection-two-attempts", 1, (12.0, 30.0), lock, 2, {}, True),
        ("touching-two-connections-one-attempt", 2, (12.0, 30.0), lock, 1, no_lock, True),
        ("reversed", 1, other, lock[::-1], 9, {}, False),
        ("before-its-own-start", 1, other, (5.0, 300.0), 9, {}, False),
        ("other-reversed", 1, other[::-1], lock, 9, {}, True),  # the refused SQL's own interval still holds
    ):
        op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        for query, (start, end) in zip(op["queries"], (first, last), strict=True):
            query.update(start_ms=max(11.0, min(start, end)), execute_start_ms=start, execute_end_ms=end,
                execute_ms=abs(end - start), end_ms=max(start, end))
        op["queries"][0]["connection"] = connection
        op["queries"][0]["wait"].update(wait)
        op["execute_ms"] = sum(query["execute_ms"] for query in op["queries"])
        summary = _summarize_one(tmp_path / name, "candidate-controls", sampler_attempts=attempts,
            operations_by_node={_LOCK_WAIT_NODE: [op]})
        run = summary["runs"][0]
        node, seen = run["nodes"][1], run["operations"][0]
        assert node["control"] == {"name": "lock_wait", "established": established,
            "reasons": [] if established else ["no_lock_sample_on_the_refused_sql"]}, name
        clock = ["sql_clock_mismatch"] * any(at in name for at in ("reversed", "own-start"))
        assert node["measurement_reasons"] == [*clock, *["wait_not_supported_by_samples"] * (not established or bool(clock))], name
        # Refused or not, what was observed of the SQL itself is kept, and nothing says what cancelled it.
        assert node["waits"].get("sampled_lock", 0) == seen["wait_counts"].get("sampled_lock", 0) == established, name
        assert seen["query_errors"] == [op["error"]] and node["rollback"] == "asserted_by_original_test"
        assert seen["longest_execute"]["execute_ms"] == max(query["execute_ms"] for query in op["queries"])
        assert node["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": sqlstate}, name


@pytest.mark.parametrize("sqlstate", ["57014", "55P03"])
def test_matrix_joint_wait_attribution_rejects_impossible_samples_and_keeps_valid_ones(tmp_path, sqlstate):
    """Internal same-connection overlap, order swaps, unrelated valid observers, and cross-node independence."""
    def set_span(q, start, end):
        q.update(start_ms=max(11.0, min(start, end)), execute_start_ms=start, execute_end_ms=end,
            execute_ms=abs(end - start), end_ms=max(start, end))

    no_lock = {"status": "sampled_no_lock", "samples": 1, "known_samples": 1,
        "categories": {"no_wait_observed": 1}, "unknown_samples": 0, "lock_wait_ms": None}
    no_sample = {"status": "unknown", "samples": 0, "known_samples": 0,
        "categories": {}, "unknown_samples": 0, "lock_wait_ms": None}

    def build_internal(order=(0, 1, 2), b_samples=1, add_spanning=False):
        op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        q_b, q_a = op["queries"]
        set_span(q_a, 30.0, 300.0)
        q_a["connection"] = 1
        set_span(q_b, 100.0, 200.0)
        q_b["connection"] = 1
        if b_samples == 0:
            q_b["wait"] = dict(no_sample)
        q_c = {**q_b, "id": 3, "connection": 2, "category": "other", "stage": None, "error": None, "wait": dict(no_lock)}
        set_span(q_c, 125.0, 175.0)
        queries = [[q_a, q_b, q_c][i] for i in order]
        if add_spanning:
            q_d = {**q_c, "id": 4, "connection": 3, "wait": dict(no_lock)}
            set_span(q_d, 11.0, 400.0)
            queries.append(q_d)
        op["queries"] = queries
        op["sql_count"] = len(queries)
        op["execute_ms"] = sum(q["execute_ms"] for q in queries)
        return op

    for name, order, b_samples, add_spanning, attempts, established in (
        ("internal-1", (0, 1, 2), 1, False, 1, False),
        ("internal-2", (0, 1, 2), 1, False, 2, True),
        ("internal-reordered-cba", (2, 1, 0), 1, False, 1, False),
        ("internal-reordered-bac", (1, 0, 2), 1, False, 1, False),
        ("internal-b-zero-samples-1", (0, 1, 2), 0, False, 1, False),
        ("internal-b-zero-samples-2", (0, 1, 2), 0, False, 2, True),
        ("internal-with-spanning-valid", (0, 1, 2), 1, True, 1, False),
    ):
        op = build_internal(order, b_samples, add_spanning)
        summary = _summarize_one(tmp_path / name, "candidate-controls", sampler_attempts=attempts,
            operations_by_node={_LOCK_WAIT_NODE: [op]})
        run = summary["runs"][0]
        node, seen = run["nodes"][1], run["operations"][0]
        assert node["control"] == {"name": "lock_wait", "established": established,
            "reasons": [] if established else ["no_lock_sample_on_the_refused_sql"]}, name
        assert node["measurement_reasons"] == ([] if established else ["wait_not_supported_by_samples"]), name
        expected_lock = 1 if established else 0
        expected_no_lock = 1 if (established or add_spanning) else 0
        assert node["waits"].get("sampled_lock", 0) == seen["wait_counts"].get("sampled_lock", 0) == expected_lock, name
        assert node["waits"].get("sampled_no_lock", 0) == seen["wait_counts"].get("sampled_no_lock", 0) == expected_no_lock, name
        expected_longest_wait = "sampled_no_lock" if add_spanning else "sampled_lock" if established else "unknown"
        assert seen["longest_execute"]["wait"] == expected_longest_wait, name
        assert seen["longest_execute"]["execute_ms"] == (389.0 if add_spanning else 270.0), name
        assert seen["query_errors"] == [op["error"]] and node["rollback"] == "asserted_by_original_test", name
        assert node["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": sqlstate}, name

    # Cross-order swap for mixed known/unknown on same connection.
    for attempts, established in ((1, False), (2, True)):
        op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        set_span(op["queries"][0], 12.0, 250.0)
        set_span(op["queries"][1], 30.0, 300.0)
        op["queries"].reverse()
        op["execute_ms"] = sum(q["execute_ms"] for q in op["queries"])
        summary = _summarize_one(tmp_path / f"mixed-swapped-{attempts}", "candidate-controls",
            sampler_attempts=attempts, operations_by_node={_LOCK_WAIT_NODE: [op]})
        node = summary["runs"][0]["nodes"][1]
        assert node["control"]["established"] is established
        assert node["waits"].get("sampled_lock", 0) == int(established)

    # Cross-connection endpoint-touching blocked by a third zero-sample peer on conn1.
    for attempts, established in ((1, False), (2, True)):
        op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        q_c, q_a = op["queries"]
        set_span(q_c, 12.0, 30.0)
        q_c["connection"] = 2
        q_c["wait"] = dict(no_lock)
        set_span(q_a, 30.0, 300.0)
        q_a["connection"] = 1
        q_p = {**q_c, "id": 3, "connection": 1, "wait": dict(no_sample)}
        set_span(q_p, 29.0, 31.0)
        op["queries"] = [q_a, q_c, q_p]
        op["sql_count"] = 3
        op["execute_ms"] = sum(q["execute_ms"] for q in op["queries"])
        summary = _summarize_one(tmp_path / f"touch-blocked-{attempts}", "candidate-controls",
            sampler_attempts=attempts, operations_by_node={_LOCK_WAIT_NODE: [op]})
        node = summary["runs"][0]["nodes"][1]
        assert node["control"]["established"] is established
        assert node["waits"].get("sampled_lock", 0) == int(established)

    # Unrelated valid conn2 query survives an individually impossible conn1 query, and no_lock stays established.
    for bad_name, bad_span, bad_wait in (
        ("covered", (12.0, 300.0), {}),
        ("over-attempts", (12.0, 20.0), {"samples": 5, "known_samples": 5, "categories": {"Lock": 5}}),
    ):
        op = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
        set_span(op["queries"][0], *bad_span)
        set_span(op["queries"][1], 30.0, 300.0)
        op["queries"][1]["wait"].update(bad_wait)
        q_valid = {**op["queries"][0], "id": 3, "connection": 2, "category": "other", "stage": None,
            "error": None, "wait": dict(no_lock)}
        set_span(q_valid, 500.0, 520.0)
        op["queries"].append(q_valid)
        op["sql_count"] = 3
        op["execute_ms"] = sum(q["execute_ms"] for q in op["queries"])
        free = _synthetic_operations(MATRIX_GROUP_BY_LABEL["candidate-controls"], _PURE_RETURN_NODE)
        summary = _summarize_one(tmp_path / f"indiv-{bad_name}", "candidate-controls", sampler_attempts=2,
            operations_by_node={_LOCK_WAIT_NODE: [op], _PURE_RETURN_NODE: free})
        locked, pure = summary["runs"][0]["nodes"][1:]
        # Verify valid conn2 query survives an individually impossible conn1 query.
        assert locked["control"]["established"] is False
        assert locked["waits"].get("sampled_no_lock", 0) == 1

    # Separate valid no_lock node stays established when lock_wait node fails with invalid waits.
    bad_op = build_internal((0, 1, 2), 1, False)
    free = _synthetic_operations(MATRIX_GROUP_BY_LABEL["candidate-controls"], _PURE_RETURN_NODE)
    for op in free:
        for q in op["queries"]:
            set_span(q, q["execute_start_ms"] + 500.0, q["execute_end_ms"] + 500.0)
    summary = _summarize_one(tmp_path / "cross-node-indep", "candidate-controls", sampler_attempts=16,
        operations_by_node={_LOCK_WAIT_NODE: [bad_op], _PURE_RETURN_NODE: free})
    locked, pure = summary["runs"][0]["nodes"][1:]
    assert locked["control"]["established"] is True
    assert pure["control"]["established"] is True
    bad_op_impossible = _make_synthetic_operation(1, "parser_admit", lock=True, sqlstate=sqlstate, until_ms=300.0)
    set_span(bad_op_impossible["queries"][0], 12.0, 300.0)
    set_span(bad_op_impossible["queries"][1], 30.0, 300.0)
    summary = _summarize_one(tmp_path / "cross-node-fail", "candidate-controls", sampler_attempts=16,
        operations_by_node={_LOCK_WAIT_NODE: [bad_op_impossible], _PURE_RETURN_NODE: free})
    locked, pure = summary["runs"][0]["nodes"][1:]
    assert locked["control"]["established"] is False
    assert pure["control"]["established"] is True


def test_read_waits_cyclic_multipiece_triangle_keeps_spanning_valid_query():
    """Three pairwise-overlapping 2-piece known demands need 2 attempts; a spanning query stays valid at 1."""
    def q(qid, conn, start, end, wait):
        return {"id": qid, "connection": conn, "start_ms": start, "injection_start_ms": None,
            "injection_end_ms": None, "injected_ms": 0.0, "execute_start_ms": start, "execute_end_ms": end,
            "execute_ms": end - start, "observer_ms": 0.0, "end_ms": end, "error": None, "wait": wait}

    def no_lock(samples=1):
        return {"status": "sampled_no_lock", "samples": samples, "known_samples": samples,
            "categories": {"no_wait_observed": samples}, "unknown_samples": 0, "lock_wait_ms": None}

    def empty():
        return {"status": "unknown", "samples": 0, "known_samples": 0,
            "categories": {}, "unknown_samples": 0, "lock_wait_ms": None}

    # q1 alone: [0,21); q2 alone: [10,21) u (29,40]; q3 alone: [0,10) u (29,40]; q4 spans all candidate points.
    # Pairwise overlaps are non-empty (q1&q2=[10,21), q2&q3=(29,40], q1&q3=[0,10)), while q1&q2&q3 is empty.
    queries = [
        q(1, 1, 0.0, 30.0, no_lock()), q(10, 1, 21.0, 30.0, empty()),
        q(2, 2, 10.0, 40.0, no_lock()), q(20, 2, 21.0, 29.0, empty()),
        q(3, 3, 0.0, 40.0, no_lock()), q(30, 3, 10.0, 29.0, empty()),
        q(4, 4, 0.0, 40.0, no_lock()),
    ]
    for attempts, expect_triangle in ((1, None), (2, "sampled_no_lock")):
        rec = {"sampler": {"mode": "live", "stopped": True, "attempts": attempts, "errors": []},
            "operations": [{"id": 1, "kind": "parser_admit", "phase": "call", "start_ms": 0.0, "end_ms": 50.0, "queries": queries}]}
        waits = _read_waits(rec)
        assert waits[id(queries[0])] == expect_triangle
        assert waits[id(queries[2])] == expect_triangle
        assert waits[id(queries[4])] == expect_triangle
        assert waits[id(queries[6])] == "sampled_no_lock"

    # Bug #2 regression: triangle + disjoint q5 + spanning q4 preserves symmetry at attempts=2.
    sym_queries = [
        q(1, 1, 0.0, 30.0, no_lock()), q(10, 1, 21.0, 30.0, empty()),
        q(2, 2, 10.0, 40.0, no_lock()), q(20, 2, 21.0, 29.0, empty()),
        q(3, 3, 0.0, 40.0, no_lock()), q(30, 3, 10.0, 29.0, empty()),
        q(4, 4, 0.0, 200.0, no_lock()),
        q(5, 5, 100.0, 200.0, no_lock()),
    ]
    for attempts, expect_bad in ((2, None), (3, "sampled_no_lock")):
        rec = {"sampler": {"mode": "live", "stopped": True, "attempts": attempts, "errors": []},
            "operations": [{"id": 1, "kind": "parser_admit", "phase": "call", "start_ms": 0.0, "end_ms": 210.0, "queries": sym_queries}]}
        waits = _read_waits(rec)
        for idx in (0, 2, 4, 7):
            assert waits[id(sym_queries[idx])] == expect_bad
        assert waits[id(sym_queries[6])] == "sampled_no_lock"

    # Bug #1 regression: remaining demand (not original comp demand) when reducing to single-piece intervals.
    multi_queries = [
        q(1, 1, 0.0, 100.0, no_lock()), q(10, 1, 20.0, 80.0, empty()),
        q(2, 2, 0.0, 30.0, no_lock(2)),
        q(3, 3, 70.0, 100.0, no_lock()),
        q(4, 4, 25.0, 35.0, no_lock()),
        q(5, 5, 85.0, 95.0, no_lock()),
    ]
    rec_ok = {"sampler": {"mode": "live", "stopped": True, "attempts": 3, "errors": []},
        "operations": [{"id": 1, "kind": "parser_admit", "phase": "call", "start_ms": 0.0, "end_ms": 110.0, "queries": multi_queries}]}
    assert None not in _read_waits(rec_ok).values()
    rec_low = {**rec_ok, "sampler": {"mode": "live", "stopped": True, "attempts": 2, "errors": []}}
    assert any(v is None for v in _read_waits(rec_low).values())


def test_matrix_a_sampler_which_did_not_stop_establishes_no_sampling_control(tmp_path):
    """All its waits are unknown already, as the probe writes them. The rollback control does not depend on them."""
    for label, established in (("sampling-failure", False), ("candidate-sampler-off", False), ("baseline-4ms-rollback", True)):
        failed = {"exit_code": 1, "passed": 0, "failed": 1} if established else {}
        controls = _summarize_one(tmp_path / label, label, sampler_stopped=False, **failed)["controls"]
        assert [(c["established"], c["reasons"]) for c in controls] == [
            (established, [] if established else ["sampler_not_stopped"])] * len(controls)


@pytest.mark.parametrize("label,group,control,reason", [
    ("candidate-controls", _edited("sampling-failure", _LOCK_WAIT_NODE, lambda ops: None), "lock_wait",
        "no_lock_sample_on_the_refused_sql"),
    ("candidate-controls", {"operations_by_node": {_LOCK_WAIT_NODE: [_lock_and_refusal_on_two_sqls()]}}, "lock_wait",
        "no_lock_sample_on_the_refused_sql"),
    ("sampling-failure", {"sampler_errors": []}, "sampling_failure", "no_actual_sampling_failure"),
    ("candidate-unloaded", {"exit_code": 1, "passed": 2, "failed": 1}, "unloaded",
        "original_test_not_passed_without_probe"),
    ("baseline-4ms-rollback", {"exit_code": 1, "passed": 0, "failed": 1, "properties_by_node": {
        BASELINE_4MS_ROLLBACK_NODE: {"baseline_fault_reached": "[]",
            "baseline_raised_class": "NativeParserConflict",
            "baseline_raised_is_deadline": "True",
            "baseline_rollback_unchanged": "False"}}}, "rollback", "persisted_state_not_confirmed"),
])
def test_matrix_controls_need_their_own_evidence(tmp_path, label, group, control, reason):
    summary = _summarize_one(tmp_path, label, **group)
    if control == "lock_wait":  # what was observed is kept, whatever it proves
        op, node = summary["runs"][0]["operations"][0], summary["runs"][0]["nodes"][1]
        assert op["error"] in op["query_errors"] and op["root_remaining_end_ms"] is not None
        assert (node["expiry"]["sqlstate"], node["rollback"]) == (op["error"]["sqlstate"], "asserted_by_original_test")
    failed = [c for c in summary["controls"] if not c["established"]]
    assert failed and all(c["name"] == control and reason in c["reasons"] for c in failed)
    # A missing Lock sample is an unestablished control, not a fabricated or failed measurement.
    assert summary["sampling_completeness"]["measurement_complete"] is True
    assert summary["sampling_completeness"]["controls_established"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


def test_matrix_summary_requires_rollback_evidence_and_source_verification(tmp_path):
    summary = _summarize_one(tmp_path / "rollback", "candidate-0ms", properties_by_node={MATRIX_NODES[0]: {}})
    assert any(r.startswith("missing_rollback_evidence:") for r in summary["runs"][0]["sampling"]["reasons"])
    changes = {"source_not_verified": {"source_verified_after": False}, "source_tree_mismatch": {"source_tree": "9" * 40},
        "sample_ms_mismatch": {"sample_ms": 20}}
    for reason, fields in changes.items():
        summary = _summarize_one(tmp_path / reason, "candidate-0ms", exit_fields=fields)
        assert reason in summary["runs"][0]["sampling"]["reasons"]
        assert summary["sampling_completeness"]["identity_mismatch_labels"] == ["candidate-0ms"]
    summary = _summarize_one(tmp_path / "interval", "candidate-0ms", receipt_sample_ms=20)
    assert "receipt_sample_ms_mismatch" in summary["runs"][0]["sampling"]["reasons"]


def _populate_full_synthetic_matrix(
    directory: Path,
    *,
    baseline_4ms_exit_code: int = 0,
    **group,
) -> None:
    _write_synthetic_meta(directory, run_scope="full", selected_labels=list(SUMMARY_ORDER))
    for spec in MATRIX_GROUP_SPECS:
        label = spec["label"]
        expected = spec["expected_calls"] or 1
        if label == "baseline-4ms" and baseline_4ms_exit_code != 0:
            _write_synthetic_group(
                directory, label, exit_code=baseline_4ms_exit_code, passed=0, failed=expected,
                **group,
            )
        elif label == "baseline-4ms-rollback":
            _write_synthetic_group(
                directory, label, exit_code=1, passed=0, failed=expected,
                **group,
            )
        else:
            _write_synthetic_group(
                directory, label, exit_code=0, passed=expected,
                **group,
            )


def test_matrix_summary_full_13_group_positive_case(tmp_path):
    run_dir = tmp_path / "full-positive"
    _populate_full_synthetic_matrix(run_dir, baseline_4ms_exit_code=1)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(run_dir)]) == 0
    summary = json.loads((run_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["run_scope"] == "full"
    assert len(summary["runs"]) == 13
    assert len(summary["test_exit_summary"]["by_label"]) == 13
    assert summary["test_exit_summary"]["nonzero_labels"] == ["baseline-4ms", "baseline-4ms-rollback"]
    assert summary["test_exit_summary"]["by_label"]["baseline-4ms"] == 1
    assert summary["test_exit_summary"]["by_label"]["baseline-4ms-rollback"] == 1
    assert summary["sampling_completeness"]["full_matrix_complete"] is True
    assert summary["sampling_completeness"]["selected_scope_complete"] is True
    assert summary["sampling_completeness"]["duplicate_labels"] == []
    assert summary["sampling_completeness"]["identity_mismatch_labels"] == []
    assert summary["sampling_completeness"]["paired_pg_version_mismatch_delays"] == []
    assert summary["sampling_completeness"]["paired_pg_version_unknown_delays"] == []
    assert summary["sampling_completeness"]["pg_version_unknown_labels"] == []
    assert summary["sampling_completeness"]["run_binding_unproven_labels"] == []
    # Reported, not hidden: without the probe there is no connection to report a version.
    assert summary["sampling_completeness"]["probe_not_loaded_labels"] == ["tooling", "candidate-unloaded"]
    assert summary["preflight_pg_server_version_num"] == 160009 and "pg_server_version_num" not in summary
    assert summary["sampling_completeness"]["missing_labels"] == []
    assert summary["sampling_completeness"]["incomplete_labels"] == []
    rollback_run = next(r for r in summary["runs"] if r["label"] == "baseline-4ms-rollback")
    rollback_node = rollback_run["nodes"][0]
    assert rollback_node["call_outcome"] == "failed"
    assert rollback_node["raised_class"] == "NativeParserConflict"
    assert rollback_node["raised_is_deadline"] is True
    assert rollback_node["case_error_class"] == "NativeParserConflict"
    assert rollback_node["rollback"] == "unchanged"
    assert rollback_node["control"] == {"name": "rollback", "established": True, "reasons": []}
    assert len(summary["paired_comparisons"]) == 3
    assert all(p["both_present"] and p["pg_version_matched"] for p in summary["paired_comparisons"])
    # candidate-controls legitimately has 0 call operations for CONTROL_NODES[0].
    controls = next(r for r in summary["runs"] if r["label"] == "candidate-controls")
    assert controls["sampling"]["complete"] is True
    assert controls["sampling"]["call_operations"] == 3
    assert controls["nodes"][0]["operations_expected"] == controls["nodes"][0]["operations_observed"] == 0
    assert {c["name"] for c in summary["controls"]} == {
        "rollback", "unloaded", "sampler_off", "lock_wait", "no_lock", "sampling_failure"}
    assert all(c["established"] for c in summary["controls"])
    assert len(summary["matrix_cells"]) == 18 and all(c["sql_counts"] for c in summary["matrix_cells"])
    assert {c["pg_server_version_num"] for c in summary["matrix_cells"]} == {160009}
    assert {c["sample_ms"] for c in summary["matrix_cells"]} == {MATRIX_SAMPLE_MS}
    key_node = MATRIX_NODES[0].split("::")[-1]
    for cell in summary["matrix_cells"]:
        if cell["node"] != key_node:
            assert cell["key_after_enqueue"] == UNKNOWN
        elif cell["label"].startswith("candidate-"):
            assert cell["key_after_enqueue"] is True
        else:
            assert cell["key_after_enqueue"] == UNKNOWN
    assert rollback_node["key_after_enqueue"] is False


def test_matrix_key_after_enqueue_marker_empty_missing_and_contradictions(tmp_path):
    key_node = MATRIX_NODES[0]
    audit_node = ROOT_REGRESSION_NODES[5]

    # 1. Present marker with probe and without probe (candidate-unloaded).
    s_present = _summarize_one(tmp_path / "present", "candidate-0ms")
    cell_present = next(c for c in s_present["matrix_cells"] if c["node"] == key_node.split("::")[-1])
    assert cell_present["parser_enqueue_completed"] is True
    assert cell_present["key_after_enqueue"] is True
    assert cell_present["rollback"] == "unchanged"

    s_unloaded = _summarize_one(tmp_path / "unloaded", "candidate-unloaded")
    n_unloaded = s_unloaded["runs"][0]["nodes"][0]
    assert n_unloaded["parser_enqueue_completed"] == UNKNOWN
    assert n_unloaded["key_after_enqueue"] is True
    assert n_unloaded["rollback"] == "unchanged"

    # 2. Explicit empty marker is False (distinct from UNKNOWN).
    no_enqueue_op = _make_synthetic_operation(
        1, "parser_admit", delay_ms=4, stages=_ADMIT_STAGES, enqueued=False, expired=True
    )
    s_empty = _summarize_one(
        tmp_path / "empty",
        "candidate-4ms",
        exit_code=1,
        passed=2,
        failed=1,
        operations_by_node={key_node: [no_enqueue_op]},
        properties_by_node={
            key_node: {
                "parser_admission_fault_reached": "[]",
                "parser_admission_fault_rollback_unchanged": "True",
            }
        },
    )
    cell_empty = next(c for c in s_empty["matrix_cells"] if c["node"] == key_node.split("::")[-1])
    assert cell_empty["parser_enqueue_completed"] is False
    assert cell_empty["key_after_enqueue"] is False
    assert cell_empty["rollback"] == "unchanged"
    assert not any("fault_reached" in r for r in s_empty["runs"][0]["sampling"]["reasons"])

    # 3. Missing marker: baseline never borrows from baseline-4ms-rollback; partial missing keeps observed side.
    full_dir = tmp_path / "full-no-borrow"
    _populate_full_synthetic_matrix(full_dir, baseline_4ms_exit_code=1)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(full_dir)]) == 0
    full_summary = json.loads((full_dir / SUMMARY_NAME).read_text(encoding="utf-8"))
    for delay in (0, 2, 4):
        b_cell = next(
            c
            for c in full_summary["matrix_cells"]
            if c["label"] == f"baseline-{delay}ms" and c["node"] == key_node.split("::")[-1]
        )
        assert b_cell["key_after_enqueue"] == UNKNOWN
    rb_node = next(r for r in full_summary["runs"] if r["label"] == "baseline-4ms-rollback")["nodes"][0]
    assert rb_node["key_after_enqueue"] is False

    s_miss_reached = _summarize_one(
        tmp_path / "miss-reached",
        "candidate-0ms",
        properties_by_node={key_node: {"parser_admission_fault_rollback_unchanged": "False"}},
    )
    n_miss_reached = s_miss_reached["runs"][0]["nodes"][0]
    assert n_miss_reached["key_after_enqueue"] == UNKNOWN
    assert n_miss_reached["rollback"] == "changed"
    assert s_miss_reached["audit"]["rollback_violations"] == 1
    assert any(r.startswith("missing_rollback_evidence:") for r in s_miss_reached["runs"][0]["sampling"]["reasons"])

    s_miss_unchanged = _summarize_one(
        tmp_path / "miss-unchanged",
        "candidate-0ms",
        properties_by_node={key_node: {"parser_admission_fault_reached": '["key_after_enqueue"]'}},
    )
    n_miss_unchanged = s_miss_unchanged["runs"][0]["nodes"][0]
    assert n_miss_unchanged["key_after_enqueue"] is True
    assert n_miss_unchanged["rollback"] == "not_observed"
    assert any(r.startswith("missing_rollback_evidence:") for r in s_miss_unchanged["runs"][0]["sampling"]["reasons"])

    # 4. Contradictions: fault without enqueue, enqueue without fault, and unexpected fault markers.
    s_no_enq = _summarize_one(
        tmp_path / "fault-no-enq",
        "candidate-0ms",
        operations_by_node={key_node: [no_enqueue_op]},
        properties_by_node={
            key_node: {
                "parser_admission_fault_reached": '["key_after_enqueue"]',
                "parser_admission_fault_rollback_unchanged": "True",
            }
        },
    )
    assert any(r.startswith("fault_reached_without_enqueue:") for r in s_no_enq["runs"][0]["sampling"]["reasons"])

    s_enq_no_fault = _summarize_one(
        tmp_path / "enq-no-fault",
        "candidate-0ms",
        properties_by_node={
            key_node: {
                "parser_admission_fault_reached": "[]",
                "parser_admission_fault_rollback_unchanged": "True",
            }
        },
    )
    assert any(r.startswith("enqueue_without_fault_reached:") for r in s_enq_no_fault["runs"][0]["sampling"]["reasons"])
    assert s_enq_no_fault["runs"][0]["nodes"][0]["key_after_enqueue"] is False

    s_wrong_marker = _summarize_one(
        tmp_path / "wrong-marker",
        "candidate-0ms",
        properties_by_node={
            key_node: {
                "parser_admission_fault_reached": '["audit"]',
                "parser_admission_fault_rollback_unchanged": "True",
            }
        },
    )
    assert any(r.startswith("unexpected_fault_marker:") for r in s_wrong_marker["runs"][0]["sampling"]["reasons"])
    assert s_wrong_marker["runs"][0]["nodes"][0]["key_after_enqueue"] == UNKNOWN

    s_wrong_audit = _summarize_one(
        tmp_path / "wrong-audit",
        "root-regressions",
        properties_by_node={
            audit_node: {
                "parser_admission_fault_reached": '["key_after_enqueue"]',
                "parser_admission_fault_rollback_unchanged": "True",
            }
        },
    )
    assert any(r.startswith("unexpected_fault_marker:") for r in s_wrong_audit["runs"][0]["sampling"]["reasons"])


def test_matrix_summary_rejects_invalid_rollback_control_and_pg_version_pair_mismatch(tmp_path):
    def _overwrite_rollback(**kwargs):
        case_dir = tmp_path / kwargs.pop("case_name")
        _populate_full_synthetic_matrix(case_dir, baseline_4ms_exit_code=1)
        (case_dir / "baseline-4ms-rollback-exit.json").unlink()
        (case_dir / "baseline-4ms-rollback.jsonl").unlink()
        _write_synthetic_group(case_dir, "baseline-4ms-rollback", **kwargs)
        assert run_matrix_cli(["--summarize-only", "--output-dir", str(case_dir)]) == 1
        return json.loads((case_dir / "deidentified-summary.json").read_text(encoding="utf-8"))

    valid_props = {
        "baseline_fault_reached": "[]",
        "baseline_raised_class": "NativeParserConflict",
        "baseline_raised_is_deadline": "True",
        "baseline_rollback_unchanged": "True",
    }
    cases = [
        (
            "normal-return",
            {"exit_code": 0, "passed": 1, "failed": 0},
            {
                "rollback_control_call_not_failed",
                "rollback_control_exit_not_nonzero",
                "rollback_control_raised_class_not_deadline_conflict",
                "rollback_control_deadline_not_confirmed",
                "rollback_control_junit_error_class_mismatch",
            },
            (),
        ),
        (
            "other-exception",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {
                        **valid_props,
                        "baseline_raised_class": "RuntimeError",
                        "baseline_raised_is_deadline": "False",
                    }
                },
                "error_class_by_node": {BASELINE_4MS_ROLLBACK_NODE: "RuntimeError"},
            },
            {
                "rollback_control_raised_class_not_deadline_conflict",
                "rollback_control_deadline_not_confirmed",
                "rollback_control_junit_error_class_mismatch",
            },
            (),
        ),
        (
            "same-class-not-deadline",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {**valid_props, "baseline_raised_is_deadline": "False"}
                },
            },
            {"rollback_control_deadline_not_confirmed"},
            (),
        ),
        (
            "missing-deadline-flag",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {
                        k: v for k, v in valid_props.items() if k != "baseline_raised_is_deadline"
                    }
                },
            },
            {"rollback_control_deadline_not_confirmed"},
            (),
        ),
        (
            "missing-raised-class",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {
                        k: v for k, v in valid_props.items() if k != "baseline_raised_class"
                    }
                },
            },
            {"rollback_control_raised_class_not_deadline_conflict"},
            (),
        ),
        (
            "setup-error",
            {"exit_code": 1, "passed": 0, "failed": 0, "setup_error": 1},
            {"not_called"},
            ("all_setup_errors",),
        ),
        (
            "state-mutated",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {**valid_props, "baseline_rollback_unchanged": "False"}
                },
            },
            {"persisted_state_not_confirmed"},
            (),
        ),
        (
            "exit-two-with-failure",
            {"exit_code": 2, "passed": 0, "failed": 1},
            {"rollback_control_exit_not_nonzero"},
            ("abnormal_exit_code:2",),
        ),
        (
            "cancelled-but-not-the-deadline",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "properties_by_node": {
                    BASELINE_4MS_ROLLBACK_NODE: {**valid_props, "baseline_raised_class": "QueryCanceled",
                        "baseline_raised_is_deadline": "False"}
                },
                "error_class_by_node": {BASELINE_4MS_ROLLBACK_NODE: "QueryCanceled"},
            },
            {"rollback_control_deadline_not_confirmed"},
            (),
        ),
        (
            "two-different-deadline-classes",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "error_class_by_node": {BASELINE_4MS_ROLLBACK_NODE: "QueryCanceled"},
            },
            {"rollback_control_junit_error_class_mismatch"},
            (),
        ),
        (
            "junit-error-class-mismatch",
            {
                "exit_code": 1,
                "passed": 0,
                "failed": 1,
                "error_class_by_node": {BASELINE_4MS_ROLLBACK_NODE: "AssertionError"},
            },
            {"rollback_control_junit_error_class_mismatch"},
            (),
        ),
    ]
    for case_name, kwargs, expected_control_reasons, expected_sampling_reasons in cases:
        summary = _overwrite_rollback(case_name=case_name, **kwargs)
        assert summary["sampling_completeness"]["full_matrix_complete"] is False, case_name
        assert summary["sampling_completeness"]["selected_scope_complete"] is False, case_name
        assert summary["sampling_completeness"]["controls_established"] is False, case_name
        rollback_run = next(r for r in summary["runs"] if r["label"] == "baseline-4ms-rollback")
        control = rollback_run["nodes"][0]["control"]
        assert control["established"] is False, case_name
        assert expected_control_reasons <= set(control["reasons"]), (case_name, control)
        for reason in expected_sampling_reasons:
            assert reason in rollback_run["sampling"]["reasons"], (case_name, rollback_run["sampling"])
        if case_name == "state-mutated":
            assert summary["audit"]["rollback_violations"] == 1
            assert summary["sampling_completeness"]["audit_clean"] is False

    # PostgreSQL may cancel the SQL first. Neither its SQLSTATE and time nor an older harness's "True" says why;
    # the observed code and state comparison stay either way.
    for name, until_ms in (("past-the-root", 761.4), ("budget-left", 759.0)):
        cancelled = _make_synthetic_operation(1, "parser_admit", delay_ms=4, stages=(), lock=True, until_ms=until_ms)
        summary = _summarize_one(tmp_path / name, "baseline-4ms-rollback", exit_code=1, passed=0, failed=1,
            properties_by_node={BASELINE_4MS_ROLLBACK_NODE: {**valid_props, "baseline_raised_class": "QueryCanceled"}},
            error_class_by_node={BASELINE_4MS_ROLLBACK_NODE: "QueryCanceled"},
            operations_by_node={BASELINE_4MS_ROLLBACK_NODE: [cancelled]})
        node = summary["runs"][0]["nodes"][0]
        assert (node["control"]["established"], node["control"]["reasons"]) == (False, ["rollback_control_deadline_not_confirmed"])
        assert node["raised_is_deadline"] == UNKNOWN
        assert (node["expiry"]["sqlstate"], node["rollback"]) == ("57014", "unchanged")
        assert summary["sampling_completeness"]["measurement_complete"] is False  # no excuse for the unreached stages

    # Paired PG16 minor-version mismatch rejects the 0ms pair and the full matrix.
    pg_dir = tmp_path / "pg-pair-mismatch"
    _populate_full_synthetic_matrix(pg_dir, baseline_4ms_exit_code=1)
    _write_synthetic_group(pg_dir, "candidate-0ms", passed=3, pg_server_version_num=160015)
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(pg_dir)]) == 1
    pg_summary = json.loads((pg_dir / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert pg_summary["sampling_completeness"]["full_matrix_complete"] is False
    assert pg_summary["sampling_completeness"]["selected_scope_complete"] is False
    assert pg_summary["sampling_completeness"]["paired_pg_version_mismatch_delays"] == ["0ms"]
    pair_0 = next(p for p in pg_summary["paired_comparisons"] if p["delay_ms"] == 0)
    assert pair_0["both_present"] is True and pair_0["pg_version_matched"] is False
    assert pair_0["baseline_pg_server_version_num"] == 160009
    assert pair_0["candidate_pg_server_version_num"] == 160015
    cand_run = next(r for r in pg_summary["runs"] if r["label"] == "candidate-0ms")
    assert "paired_pg_version_mismatch:0ms" in cand_run["sampling"]["reasons"]
    base_run = next(r for r in pg_summary["runs"] if r["label"] == "baseline-0ms")
    assert "paired_pg_version_mismatch:0ms" in base_run["sampling"]["reasons"]


def _summarize_cli(directory: Path, *labels: str) -> tuple[int, dict]:
    rc = run_matrix_cli(["--summarize-only", "--output-dir", str(directory), *labels])
    return rc, json.loads((directory / SUMMARY_NAME).read_text(encoding="utf-8"))


@pytest.mark.parametrize("change,received,cause,evidence", [
    # A cancelled SQL, returned after the root: an independent cancellation before it can return that late too.
    *(({"lock": True, "sqlstate": sqlstate, "until_ms": until}, None, UNKNOWN, None)
        for sqlstate in ("57014", "55P03") for until in (760.0, 761.4, 900.0)),
    ({"lock": True, "until_ms": 759.0}, None, UNKNOWN, None),
    ({"lock": True, "until_ms": 759.0, "sqlstate": "55P03", "end_ms": 900.0}, None, UNKNOWN, None),
    ({"lock": True, "until_ms": 300.0}, None, UNKNOWN, None),
    ({"error": "QueryCanceled", "end_ms": 900.0}, None, UNKNOWN, None),  # no SQL of its own shows the cancellation
    ({"lock": True, "budgets": []}, None, UNKNOWN, None),
    # A conflict or a 409 after a late, successful SQL: only a test which read the message knows.
    ({"expired": True}, None, UNKNOWN, None),
    ({"expired": True, "error": None, "http_status": 409}, None, UNKNOWN, None),
    ({"error": "NativeParserConflict"}, None, UNKNOWN, None),
    ({"expired": True}, True, "root_deadline", "root_conflict_received_by_test"),
    ({"expired": True}, False, None, None),
    # An earlier SQL deadline (or one nobody recorded) may be what cancelled it, however late it returned.
    *(({"lock": True, "sqlstate": sqlstate, "until_ms": 761.4, "shortened": by}, None, UNKNOWN, None)
        for sqlstate in ("57014", "55P03") for by in (500.0, 0.5, None)),
    # An earlier source approval raises the same message.
    ({"expired": True, "shortened": 500.0}, True, UNKNOWN, None),
    ({"expired": True, "shortened": None}, True, UNKNOWN, None),
    ({"error": "NativeParserUnavailable", "end_ms": 900.0}, None, None, None),
    ({"end_ms": 900.0}, True, None, None),  # late, but it succeeded
])
def test_only_direct_evidence_proves_the_root_deadline(change, received, cause, evidence):
    made = {key: change[key] for key in ("lock", "expired", "sqlstate", "until_ms") if key in change}
    op = _make_synthetic_operation(1, "parser_admit", **made)
    op["budgets"][0]["sql_deadline_shortened_ms"] = change.get("shortened", 0.0)
    if "error" in change:
        op["error"] = change["error"] and {"class": change["error"],
            "sqlstate": "57014" if change["error"] == "QueryCanceled" else None}
    op.update({key: change[key] for key in ("end_ms", "budgets", "http_status") if key in change})
    expiry = _expiry(op, root_conflict_received=received)
    assert (expiry["cause"], expiry["evidence"]) == (cause, evidence)
    assert expiry["sqlstate"] == (op["error"] or {"sqlstate": None})["sqlstate"]  # observed is kept, whatever the cause


def _copy_batch(source: Path, dest: Path, *, receipts_from: Path | None = None, label: str = "candidate-0ms") -> Path:
    """A kept batch without its summary, optionally with one group's timing file taken from another batch."""
    dest.mkdir()
    for path in source.iterdir():
        if path.name != SUMMARY_NAME:
            (dest / path.name).write_bytes(path.read_bytes())
    if receipts_from is not None:
        (dest / f"{label}.jsonl").write_bytes((receipts_from / f"{label}.jsonl").read_bytes())
    return dest


@pytest.mark.parametrize("shape,rc_alone,reasons", [
    # As kept from the 160009 and 160015 batches: neither file says which run it belongs to.
    ("both-legacy", 0, ["exit_run_id_missing", "exit_receipt_sha256_missing", "receipt_run_id_missing"]),
    ("legacy-exit", 0, ["exit_run_id_missing", "exit_receipt_sha256_missing"]),
    ("legacy-timing", 1, ["receipt_run_id_missing", "receipt_sha256_mismatch"]),
    ("both-current", 1, ["run_id_mismatch", "receipt_sha256_mismatch"]),
    # The same ID proves nothing for a file which is not the one the exit receipt describes.
    ("same-id-other-bytes", 1, ["receipt_sha256_mismatch", "exit_pg_version_mismatch"]),
])
def test_matrix_timing_file_from_another_batch_never_pairs(tmp_path, shape, rc_alone, reasons):
    """Same label, commit, probe, nodes, settings and 3/3 result; only the batch differs."""
    labels = ["baseline-0ms", "candidate-0ms"]
    first, second = tmp_path / "pg-160009", tmp_path / "pg-160015"
    for directory in (first, second):
        _write_synthetic_meta(directory, run_scope="partial", selected_labels=labels)
        _write_synthetic_group(directory, "baseline-0ms", passed=3)
    _write_synthetic_group(first, "candidate-0ms", passed=3, legacy=shape in ("both-legacy", "legacy-exit"))
    _write_synthetic_group(second, "candidate-0ms", passed=3, legacy=shape in ("both-legacy", "legacy-timing"),
        run_id=("d" if shape == "same-id-other-bytes" else "e") * 32,
        pg_server_version_num=160015 if shape == "same-id-other-bytes" else 160009)
    mixed = _copy_batch(first, tmp_path / "mixed", receipts_from=second)
    rc, summary = _summarize_cli(mixed)
    (pair,), completeness = summary["paired_comparisons"], summary["sampling_completeness"]
    assert rc == 1 and completeness["selected_scope_complete"] is False
    assert pair["both_present"] is True and pair["pg_version_matched"] is None
    assert (pair["baseline_pg_server_version_num"], pair["candidate_pg_server_version_num"]) == (160009, None)
    assert pair["unknown_reasons"] == {"candidate-0ms": reasons}
    assert completeness["paired_pg_version_unknown_delays"] == ["0ms"]
    assert completeness["run_binding_unproven_labels"] == ["candidate-0ms"]
    # The original exit code is kept either way; only a contradiction makes the group itself unusable.
    (mixed / SUMMARY_NAME).unlink()
    rc, summary = _summarize_cli(mixed, "candidate-0ms")
    assert rc == rc_alone and summary["test_exit_summary"]["by_label"] == {"candidate-0ms": 0}
    # The unmixed current batch is the positive control.
    if shape == "both-current":
        rc, summary = _summarize_cli(first)
        assert rc == 0 and summary["paired_comparisons"][0]["pg_version_matched"] is True


@pytest.mark.parametrize("legacy", [False, True])
def test_matrix_other_batchs_timing_never_reaches_the_summary(tmp_path, legacy):
    """As kept in final-crossbatch: an exit with 3 failures beside a file with 2 calls and a setup error."""
    labels = ["baseline-4ms", "candidate-4ms"]
    first, second = tmp_path / "first", tmp_path / "second"
    for directory, group in ((first, {"failed": 3}), (second, {"failed": 2, "setup_error": 1, "run_id": "e" * 32})):
        _write_synthetic_meta(directory, run_scope="partial", selected_labels=labels)
        _write_synthetic_group(directory, "baseline-4ms", exit_code=1, failed=3)
        _write_synthetic_group(directory, "candidate-4ms", exit_code=1, legacy=legacy, **group)
    rc, summary = _summarize_cli(_copy_batch(first, tmp_path / "mixed", receipts_from=second, label="candidate-4ms"))
    _assert_unread(summary, "candidate-4ms")
    run, (pair,) = summary["runs"][1], summary["paired_comparisons"]
    assert rc == 1 and pair["pg_version_matched"] is None
    # Another execution's file says nothing about this JUnit. Where a file comes from is not known without its ID or
    # hash, so an older one which contradicts the third node leaves that node and the totals unproven.
    proven = dict.fromkeys(("passed", "failed", "setup_error", "skipped"), UNKNOWN) if legacy else {
        "passed": 0, "failed": 3, "setup_error": 0, "skipped": 0}
    assert run["test_exit"] == {"exit_code": 1, "status": "nonzero", **proven}
    assert run["counts"] == _junit_counts(*["failure"] * 3) and [c["outcome"] for c in run["cases"]] == ["failure"] * 3
    assert [n["call_outcome"] for n in run["nodes"]] == ["failed", "failed", None if legacy else "failed"]
    assert not any(r.startswith(("setup_errors", "partial_calls")) for r in run["sampling"]["reasons"])
    # Older files have no ID to compare, but these two results cannot be one execution's either.
    assert set(run["run_binding"]["reasons"]) >= {"junit_phase_outcome_mismatch"} if legacy else (
        run["run_binding"]["reasons"] == ["run_id_mismatch", "receipt_sha256_mismatch"])


def _assert_unread(summary: dict, label: str) -> None:
    """Whatever a timing file would show is unknown; only the exit receipt's own result is left."""
    run = next(r for r in summary["runs"] if r["label"] == label)
    completeness = summary["sampling_completeness"]
    assert (run["run_binding"]["trust"], run["run_binding"]["proven"]) == ("untrusted", False)
    assert run["pg_server_version_num"] is None
    assert run["receipt_pg_server_versions"] == run["session"] == run["operations"] == UNKNOWN
    assert {run["sampling"][key] for key in ("effective_calls", "setup_errors", "teardown_errors", "call_operations")} == {UNKNOWN}
    assert run["sampling"]["complete"] is False
    for node in [*run["nodes"], *(c for c in summary["matrix_cells"] if c["label"] == label)]:
        own = {"deadline_reached", "parser_enqueue_completed", "key_after_enqueue", "rollback", "waits", "not_reached", "sql_counts",
            "raised_class", "raised_is_deadline", "operations_observed", "sampler_attempts", "sampler_errors"} & set(node)
        assert {key: node[key] for key in own} == dict.fromkeys(own, UNKNOWN)
        assert node["expiry"] == {"cause": UNKNOWN, "evidence": None, "sqlstate": UNKNOWN}
    controls = [c for c in summary["controls"] if c["label"] == label]
    assert all(c["established"] == UNKNOWN and c["reasons"] == ["receipt_untrusted"] for c in controls)
    assert len(controls) == len(MATRIX_GROUP_BY_LABEL[label]["controls"])
    assert completeness["controls_established"] is (not controls and all(c["established"] is True for c in summary["controls"]))
    assert completeness["untrusted_labels"] == [label] and completeness["audit_clean"] is False
    assert completeness["measurement_complete"] is completeness["selected_scope_complete"] is False


def _matrix_cases(*outcomes: str, nodes=MATRIX_NODES, error_phase: str | None = None) -> list[dict]:
    return [{"classname": _expected_junit_classname(n), "name": n.split("::", 1)[-1], "outcome": outcome, "properties": {},
        **({"error_phase": error_phase} if outcome == "setup_error" else {})} for n, outcome in zip(nodes, outcomes, strict=True)]


def _junit_counts(*outcomes: str) -> dict[str, int]:
    return {k: outcomes.count(k) for k in _OUTCOMES}


@pytest.mark.parametrize("group,trust,status,reason", [
    ({}, "bound", "nonzero", None),
    ({"exit_code": 0, "passed": 3, "failed": 0}, "bound", "passed", None),
    ({"legacy": True}, "single_only", "nonzero", "exit_run_id_missing"),
    ({"exit_fields": {"run_id": "e" * 32}}, "untrusted", "nonzero", "run_id_mismatch"),
    ({"exit_fields": {"receipt_sha256": "0" * 64}}, "untrusted", "nonzero", "receipt_sha256_mismatch"),
    ({"exit_fields": {"pg_server_version_num": 160015}}, "untrusted", "nonzero", "exit_pg_version_mismatch"),
    ({"session_exitstatus": 0}, "untrusted", "nonzero", "session_exit_mismatch"),
    ({"write_session": False}, "untrusted", "nonzero", "missing_session_record"),
    ({"write_session": False, "legacy": True}, "untrusted", "nonzero", "missing_session_record"),
    ({"extra_session": True}, "untrusted", "nonzero", "duplicate_session_record"),
    ({"trailing_after_session": True}, "untrusted", "nonzero", "session_not_last_record"),
    # Contradictions known without any run ID: an older receipt is refused for them as well.
    *(({**group, "legacy": legacy}, "untrusted", status, reason) for legacy in (False, True) for group, status, reason in (
        ({"session_phase_counts": {"call:failed": 2}}, "nonzero", "phase_counts_mismatch"),
        ({"exit_code": 0}, "passed", "exit_code_result_mismatch"),
        ({"exit_code": 0, "exit_fields": {"counts": None, "cases": None}}, "passed", "exit_code_result_mismatch"),
        # Either JUnit field alone, the other null or left out, against passing and against failing phases.
        *(({"exit_code": code, "passed": 3 - failed, "failed": failed, "exit_fields": {gone: absent, left: wrong}}, status,
            (*exit_reason, compared, f"missing_junit_{gone}"))
            for absent in (None, ...) for code, failed, status, outcomes, exit_reason in (
                (0, 0, "passed", ("failure", "passed", "passed"), ["exit_code_result_mismatch"]),
                (1, 3, "nonzero", ("passed",) * 3, []))  # the phases have the failures which the exit tells of
            for left, gone, compared, wrong in (("cases", "counts", "junit_phase_outcome_mismatch", _matrix_cases(*outcomes)),
                ("counts", "cases", "junit_counts_mismatch", _junit_counts(*outcomes)))),
        # The exit agrees; only the nodes, or only the totals, do not.
        ({"passed": 2, "failed": 1, "exit_fields": {"counts": None, "cases": _matrix_cases("failure", "passed", "passed")}},
            "nonzero", "junit_phase_outcome_mismatch"),
        ({"exit_fields": {"counts": _junit_counts("failure", "failure", "passed"), "cases": None}}, "nonzero",
            "junit_counts_mismatch"),
        # What is left of a partly rejected field still proves a failure.
        ({"exit_code": 0, "passed": 3, "failed": 0, "exit_fields": {"counts": {"failure": 1}, "cases": None}}, "passed",
            ("malformed_junit_counts", "exit_code_result_mismatch")),
        ({"exit_code": 0, "passed": 3, "failed": 0, "exit_fields": {"counts": None}, "cases_override": _matrix_cases(
            "failure", "passed", "other")}, "passed", ("malformed_junit_cases", "exit_code_result_mismatch")),
        ({"passed": 3, "failed": 0}, "nonzero", "exit_code_result_mismatch"),
        ({"exit_fields": {"counts": {"passed": 1, "failure": 2, "setup_error": 0, "skipped": 0}}}, "nonzero",
            "junit_counts_mismatch"),
        # The same totals, by node: another failure, a node twice instead of the third, the other end's error.
        ({"passed": 2, "failed": 1, "cases_override": _matrix_cases("failure", "passed", "passed")}, "nonzero",
            "junit_phase_outcome_mismatch"),
        ({"cases_override": _matrix_cases(*["failure"] * 3, nodes=[*MATRIX_NODES[:2], MATRIX_NODES[1]])}, "nonzero",
            "junit_phase_outcome_mismatch"),
        # A node which is not this group's, in one of the two only.
        ({"cases_override": _matrix_cases(*["failure"] * 3, nodes=[*MATRIX_NODES[:2], _LOCK_WAIT_NODE])}, "nonzero",
            "junit_phase_nodes_mismatch"),
        ({"passed": 2, "failed": 0, "setup_error": 1, "teardown_error": 1,
            "cases_override": _matrix_cases("passed", "passed", "setup_error", error_phase="setup")}, "nonzero",
            "junit_phase_outcome_mismatch"),
        # Every element answers: the other end's error left out, and elements which are not that outcome's.
        *(({"passed": 2, "failed": 0, "setup_error": 1, "cases_override": [*_matrix_cases("passed", "passed", nodes=MATRIX_NODES[:2]),
            {**_matrix_cases("setup_error", nodes=MATRIX_NODES[2:], error_phase="setup")[0], "elements": elements}]}, "nonzero",
            reason) for elements, reason in ((["setup_error", "teardown_error"], "junit_phase_outcome_mismatch"),
                (["teardown_error"], "junit_case_elements_mismatch"))),
        *(({"nodes": [*MATRIX_NODES, MATRIX_NODES[0]], "failed": 4}, "nonzero", duplicate)
            for duplicate in ("duplicate_node_phase", "duplicate_test_nodes")))),
    # A missing field which nothing contradicts is only missing; the group stays as readable as before.
    *(({"exit_code": code, "passed": 3 - failed, "failed": failed, "legacy": legacy, "exit_fields": dict.fromkeys(gone, absent)},
        "single_only" if legacy else "bound", status, "exit_run_id_missing" if legacy else None)
        for legacy in (False, True) for absent in (None, ...) for code, failed, status in ((0, 0, "passed"), (1, 3, "nonzero"))
        for gone in (("counts",), ("cases",), ("counts", "cases"))),
    # Unreadable is not contradictory, but a partly rejected JUnit proves no result either.
    ({"exit_fields": {"counts": {"passed": 0, "failure": 3}}}, "untrusted", "nonzero", "malformed_junit_counts"),
    ({"cases_override": _matrix_cases("failure", "failure", "other")}, "untrusted", "nonzero", "malformed_junit_cases"),
    ({"exit_fields": {"probe_sha256": "f" * 64}}, "untrusted", "nonzero", "identity_mismatch"),
    ({"write_receipt": False}, "untrusted", "nonzero", "missing_probe_receipt"),
    ({"extra_jsonl_field": {"unlisted": 1}}, "untrusted", "nonzero", "unreadable_probe_receipt"),
    # Nor can a field of the wrong type pass for a missing one, beside an otherwise passing group either.
    *(({"exit_code": 0, "passed": 3, "failed": 0, "legacy": legacy, "exit_fields": {field: wrong}}, "untrusted", "passed",
        f"malformed_junit_{field}") for legacy in (False, True) for field, wrongs in (
            ("counts", ("3", 3, [3], {"passed": "3", "failure": 0, "setup_error": 0, "skipped": 0})),
            ("cases", ("3", {"passed": 3}, [None], [*_matrix_cases("passed", "passed", "passed"), "other"]))) for wrong in wrongs),
    # Every readable case passed and no counts are left: still no total, and no node is called missing.
    ({"exit_code": 0, "passed": 3, "failed": 0, "exit_fields": {"counts": ...},
        "cases_override": _matrix_cases("passed", "passed", "other")}, "untrusted", "passed", "malformed_junit_cases"),
    *(({"exit_fields": {field: wrong}}, "untrusted", "nonzero", f"malformed_exit_{field}") for field, wrong in (
        ("run_id", 7), ("receipt_sha256", "0"), ("pg_server_version_num", "160009"), ("receipt_rejected_fields", "test"))),
    ({"exit_fields": {"receipt_rejected_fields": ["test.operations[]"]}}, "untrusted", "nonzero", "unreadable_probe_receipt"),
    ({"exit_fields": {"timed_out": "true"}}, "untrusted", UNKNOWN, "exit_code_unknown"),
    # A version which contradicts the timing file's own does so without a run ID or a hash as well.
    *(({"exit_fields": {**dict.fromkeys(gone, ...), "pg_server_version_num": 160015}}, "untrusted", "nonzero",
        "exit_pg_version_mismatch") for gone in (("run_id",), ("receipt_sha256",), ("run_id", "receipt_sha256"))),
    *(({"exit_fields": {**dict.fromkeys(gone, ...), **version}}, "single_only", "nonzero", f"exit_{named}_missing")
        for gone, version, named in ((("run_id",), {}, "run_id"), (("receipt_sha256",), {}, "receipt_sha256"),
            ((), {"pg_server_version_num": ...}, "pg_version"), (("run_id",), {"pg_server_version_num": None}, "run_id"))),
    *(({"exit_fields": {"exit_code": value}}, "untrusted", UNKNOWN, "exit_code_unknown")
        for value in (..., None, "1", 1.0, True)),
    # A timeout is what the runner says it is: never a guess from a missing code, nor beside a real one.
    ({"exit_fields": {"exit_code": None, "timed_out": False}}, "untrusted", UNKNOWN, "exit_code_unknown"),
    ({"exit_fields": {"exit_code": ..., "timed_out": True}}, "untrusted", UNKNOWN, "exit_code_unknown"),
    ({"exit_fields": {"timed_out": True}}, "untrusted", UNKNOWN, "exit_code_unknown"),
    ({"exit_fields": {"exit_code": None, "timed_out": True}}, "untrusted", "timeout", "process_timeout"),
    # A killed run: no session, no JUnit, one of three nodes finished.
    ({"exit_fields": {"exit_code": None, "timed_out": True, "counts": None, "cases": None}, "write_session": False,
        "nodes": MATRIX_NODES[:1], "failed": 1}, "untrusted", "timeout", "missing_session_record"),
])
def test_matrix_trust_in_a_receipt_decides_every_field_below_it(tmp_path, group, trust, status, reason):
    label = "candidate-4ms"
    _write_synthetic_meta(tmp_path, run_scope="partial", selected_labels=["baseline-4ms", label])
    _write_synthetic_group(tmp_path, "baseline-4ms", exit_code=1, failed=3)
    group = {"exit_code": 1, "failed": 3, **group}
    _write_synthetic_group(tmp_path, label, **group)
    rc, summary = _summarize_cli(tmp_path)
    run, (pair,) = summary["runs"][1], summary["paired_comparisons"]
    written = json.loads((tmp_path / f"{label}-exit.json").read_text(encoding="utf-8"))
    assert run["run_binding"]["trust"] == trust and run["run_binding"]["proven"] is (trust == "bound")
    absent = {f"missing_junit_{field}" for field in ("counts", "cases") if written.get(field) is None}
    assert absent == {r for r in run["sampling"]["reasons"] if r.startswith("missing_junit_")}
    expected = {reason} if isinstance(reason, str) else set(reason or ())
    assert expected <= {*run["run_binding"]["reasons"], *absent} if expected else run["run_binding"]["reasons"] == []
    assert pair["pg_version_matched"] is (True if trust == "bound" else None)
    # The exit itself: a valid code, zero or not, is kept; everything else is named, never guessed.
    known = status in ("passed", "nonzero")
    assert (run["test_exit"]["status"], run["test_exit"]["exit_code"]) == (status, written["exit_code"] if known else None)
    shown = written["exit_code"] if known else status
    exits = summary["test_exit_summary"]
    assert exits["by_label"][label] == shown
    # Only a real non-zero integer is a non-zero exit.
    assert (exits["nonzero_labels"], exits["timeout_labels"], exits["unknown_labels"]) == (
        ["baseline-4ms", *[label] * (status == "nonzero")], [label] * (status == "timeout"), [label] * (status == UNKNOWN))
    assert {c["exit_code"] for c in summary["matrix_cells"] if c["label"] == label} == {shown}
    junit = (run["test_exit"]["passed"], run["test_exit"]["failed"])
    cases = written.get("cases") if isinstance(written.get("cases"), list) else []
    seen = [c["outcome"] if isinstance(c, dict) and c["outcome"] in _OUTCOMES else None for c in cases]
    # A total only of results which could all be read and which nothing contradicts; what was written is kept below.
    names = [c["name"] for c in cases if isinstance(c, dict)]
    unproven = not seen or None in seen or len(set(names)) < len(names) or any(
        r.startswith(("junit_", "exit_code_")) and r.endswith("_mismatch") for r in expected)
    if written.get("cases") is None and trust != "untrusted":  # the timing file alone proves how every node ended
        assert (*junit, run["test_exit"]["skipped"]) == (group["passed"], group["failed"], 0)
    else:
        assert junit == ((UNKNOWN, UNKNOWN) if unproven else (seen.count("passed"), seen.count("failure")))
        assert run["test_exit"]["skipped"] == (UNKNOWN if unproven else 0)
    assert run["sampling"]["skipped"] == run["test_exit"]["skipped"]
    assert [c and c["outcome"] for c in run["cases"] or ()] == seen
    totals = written.get("counts")
    assert run["counts"] == ({k: v if _is_strict_int(v) else None for k, v in totals.items()} if isinstance(totals, dict) else None)
    if not seen or None in seen:
        assert not {r.split(":")[0] for r in run["sampling"]["reasons"]} & {"junit_missing_expected_nodes", "partial_calls",
            "no_effective_calls", "all_setup_errors"}
    assert run["sampling"]["complete"] is (trust != "untrusted" and not absent)
    assert rc == (0 if trust == "bound" and not absent else 1)
    if trust == "untrusted":
        _assert_unread(summary, label)
        return
    cells = [c for c in summary["matrix_cells"] if c["label"] == label]
    assert [c["sql_counts"] for c in cells] == [[[8, 1]], [[3, 1]] * 2, [[3, 1]] * 2]
    assert {c["pg_server_version_num"] for c in cells} == {160009 if trust == "bound" else None}


SETUP_ERROR = {"outcome": "setup_error", "error_phase": "setup"}
NOTHING, REFUSED = (UNKNOWN,) * 3, "receipt_untrusted"
UNPROVEN = ["setup_errors:unknown", "teardown_errors:unknown", "calls_unknown:1"]


# The third node's testcases beside two passing ones; then (effective calls, setup errors, teardown errors), every reason
# and the third control's. A refused group keeps the exit, the testcases as written and what JUnit says of the other two.
@pytest.mark.parametrize("last,stages,reasons,control", [
    *(([{"outcome": "passed", **elements}], (3, 0, 0), [], None) for elements in ({}, {"elements": []})),
    # An older receipt kept one error per testcase: its setup error says nothing about the teardown after it.
    ([SETUP_ERROR], (2, 1, UNKNOWN), ["setup_errors:1", "teardown_errors:unknown", "partial_calls:2/3"], "not_called"),
    ([{**SETUP_ERROR, "elements": ["setup_error"]}], (2, 1, 0), ["setup_errors:1", "partial_calls:2/3"], "not_called"),
    ([{**SETUP_ERROR, "elements": ["setup_error", "teardown_error"]}], (2, 1, 1),
        ["setup_errors:1", "teardown_errors:1", "partial_calls:2/3"], "not_called"),
    ([{"outcome": "setup_error", "error_phase": "teardown"}], (UNKNOWN, 0, 1), ["teardown_errors:1", "calls_unknown:1"], "call_unknown"),
    # With every element kept the call was no skip: it ran, and only how it ended is not known.
    ([{"outcome": "setup_error", "error_phase": "teardown", "elements": ["teardown_error"]}], (3, 0, 1),
        ["teardown_errors:1", "calls_unknown:1"], "call_unknown"),
    *(([{"outcome": "setup_error", **phase}], NOTHING, UNPROVEN, "call_unknown")
        for phase in ({}, {"error_phase": "unknown"}, {"error_phase": "unknown", "elements": ["unknown_error"]})),
    *(([{"outcome": "skipped", **elements}], (UNKNOWN, 0, 0), ["skipped_cases:1", "calls_unknown:1"], "call_unknown")
        for elements in ({}, {"elements": ["skipped"]})),
    # A failed call's skipped teardown hides nothing about the call, nor does its failed one in a second testcase.
    ([{"outcome": "failure", "elements": ["failure", "skipped"]}], (3, 0, 0), [], NOT_PASSED),
    *(([{"outcome": "failure", **first}, {"outcome": "setup_error", "error_phase": "teardown", **second}], (3, 0, 1),
        ["teardown_errors:1"], NOT_PASSED) for first, second in (({}, {}), ({"elements": ["failure"]}, {"elements": ["teardown_error"]}))),
    # No testcase: exit 0 lets no phase fail, and nothing more is known. Two which are not one execution's: no total is known.
    ([], (UNKNOWN, 0, 0), ["junit_missing_expected_nodes", "calls_unknown:1"], "call_unknown"),
    *((twice, NOTHING, ["junit_duplicate_nodes", *UNPROVEN], "call_unknown") for twice in (
        [{"outcome": "passed"}] * 2, [SETUP_ERROR] * 2, [{**SETUP_ERROR, "elements": ["setup_error"]}] * 2,
        [{"outcome": "setup_error", "error_phase": "teardown"}] * 2, [{"outcome": "failure"}] * 2,
        [{"outcome": "passed"}, SETUP_ERROR], [{"outcome": "setup_error", "error_phase": "teardown"}, {"outcome": "failure"}])),
    # Unreadable elements are neither an older receipt's missing ones nor none at all.
    *(([{**SETUP_ERROR, "elements": wrong}], NOTHING, [f"exit_schema:.cases[].elements{at}", "malformed_junit_cases"], REFUSED)
        for wrong, at in (("setup_error", ""), (None, ""), (7, ""), (["other"], "[]"), ([None], "[]"), (["setup_error", 7], "[]"))),
    ([{"outcome": "passed", "elements": ["other"]}], NOTHING, ["exit_schema:.cases[].elements[]", "malformed_junit_cases"], REFUSED),
    ([{"outcome": "passed"}, {"outcome": "other"}], NOTHING,
        ["exit_schema:.cases[].outcome", "junit_duplicate_nodes", "malformed_junit_cases"], REFUSED),
    # Readable, but the testcase contradicts itself, or is none which pytest writes for any execution.
    *(([case], NOTHING, ["junit_case_elements_mismatch"], REFUSED) for case in (
        {**SETUP_ERROR, "elements": []}, {**SETUP_ERROR, "elements": ["failure"]}, {**SETUP_ERROR, "elements": ["teardown_error"]},
        {**SETUP_ERROR, "elements": ["setup_error", "failure"]}, {**SETUP_ERROR, "elements": ["setup_error"] * 2},
        {"outcome": "setup_error", "error_phase": "teardown", "elements": ["failure", "teardown_error"]},
        {"outcome": "setup_error", "error_phase": "teardown", "elements": ["teardown_error", "setup_error"]},
        {"outcome": "failure", "elements": []}, {"outcome": "failure", "elements": ["skipped", "failure"]},
        {"outcome": "failure", "error_phase": "setup"}, {"outcome": "passed", "error_phase": "setup"},
        {"outcome": "passed", "error_class": "AssertionError"}, {"outcome": "failure", "skip_category": "other"},
        {"outcome": "passed", "elements": ["failure"]}, {"outcome": "skipped", "elements": ["skipped"] * 3})),
])
def test_matrix_without_the_probe_counts_only_what_junit_proves(tmp_path, last, stages, reasons, control):
    identity = _matrix_cases("passed", nodes=MATRIX_NODES[2:])[0]
    cases = [*_matrix_cases("passed", "passed", nodes=MATRIX_NODES[:2]), *({**identity, **case} for case in last)]
    reached, unchanged = _fault_properties(MATRIX_GROUP_BY_LABEL["candidate-unloaded"], MATRIX_NODES[0])
    cases[0]["properties"] = {reached: '["key_after_enqueue"]', unchanged: "True"}
    counts = _junit_counts(*(c["outcome"] for c in cases))
    exit_code = int(bool(counts["failure"] or counts["setup_error"]))
    summary = _summarize_one(
        tmp_path, "candidate-unloaded", cases_override=cases, exit_fields={"counts": counts}, exit_code=exit_code)
    run = summary["runs"][0]
    sampling = run["sampling"]
    assert run["run_binding"]["trust"] == ("untrusted" if control == REFUSED else "single_only")
    assert (sampling["effective_calls"], sampling["setup_errors"], sampling["teardown_errors"]) == stages
    assert sampling["reasons"] == reasons and sampling["complete"] is not bool(reasons)
    assert [n["call_outcome"] for n in run["nodes"]] == ["passed", "passed", {None: "passed", NOT_PASSED: "failed"}.get(control)]
    assert [c["reasons"] for c in summary["controls"]] == (
        [[REFUSED]] * 3 if control == REFUSED else [[], [], [] if control is None else [control]])
    assert [c["established"] for c in summary["controls"]] == (
        [UNKNOWN] * 3 if control == REFUSED else [True, True, control is None])
    # The exit and every testcase stay as written; JUnit's own totals need each of them to be readable.
    assert run["test_exit"]["exit_code"] == exit_code and run["counts"] == counts and len(run["cases"]) == len(cases)
    assert [run["test_exit"][k] for k in ("passed", "failed", "setup_error", "skipped")] == (
        [UNKNOWN] * 4 if control == REFUSED or "junit_duplicate_nodes" in reasons
        # An error which can be the teardown's hides whether a failed call's own testcase is lost: `counts` keep the 0 written.
        else [UNKNOWN if k == "failure" and control == "call_unknown" and counts["setup_error"] else counts[k] for k in _OUTCOMES]
        if last else [UNKNOWN, 0, 0, UNKNOWN])
    assert sampling["skipped"] == run["test_exit"]["skipped"]


@pytest.mark.parametrize("exit_code", [0, 1, 5])
@pytest.mark.parametrize("all_passed", [False, True])
@pytest.mark.parametrize("label", ["candidate-unloaded", "candidate-0ms", "tooling"])
def test_matrix_a_group_without_any_result_has_no_totals(tmp_path, label, all_passed, exit_code):
    """Nothing collected is not zero errors, zero of zero nodes is not every setup failing, and a total names no node."""
    nodes = len(_whole_tooling_file()) if label == "tooling" else 3
    counts = _junit_counts(*["passed"] * nodes * all_passed)
    summary = _summarize_one(tmp_path, label, exit_code=exit_code, nodes=[],
        **({"cases_override": [{}]} if label == "tooling" else {}), exit_fields={"counts": counts, "cases": [],
        **({"collected_cases": _tooling_receipt()["exit_fields"]["collected_cases"]} if label == "tooling" else {})})
    run = summary["runs"][0]
    reasons, sampling = run["sampling"]["reasons"], run["sampling"]
    assert {sampling[k] for k in ("effective_calls", "setup_errors", "teardown_errors", "skipped")} == {UNKNOWN}
    assert not {r.split(":")[0] for r in reasons} & {"all_setup_errors", "no_effective_calls", "partial_calls", "skipped_cases"}
    assert summary["sampling_completeness"]["all_setup_error_labels"] == []
    assert run["counts"] == counts and {run["test_exit"][k] for k in ("passed", "failed", "setup_error", "skipped")} == {UNKNOWN}
    # Every node is missing, so only as many passed ones can contradict exit 1; it is kept, and no node is known to have failed.
    refused = all_passed and exit_code == 1
    assert run["run_binding"]["trust"] == ("untrusted" if refused else "single_only" if label != "candidate-0ms" else "bound")
    assert ("exit_code_result_mismatch" in reasons) is refused and (f"calls_unknown:{nodes}" in reasons) is not refused
    assert run["test_exit"]["exit_code"] == exit_code and (f"abnormal_exit_code:{exit_code}" in reasons) is (exit_code == 5)
    assert [n["call_outcome"] for n in run["nodes"]] == [None] * (0 if label == "tooling" else 3)
    assert {c["established"] for c in summary["controls"]} <= {UNKNOWN if refused else False}


PASS, FAIL = ("passed", "passed", "passed"), ("passed", "failed", "passed")
SETUP_FAIL, TWO_FAIL = ("failed", None, "passed"), ("passed", "failed", "failed")
MISSING_PHASE, LOST = ["missing_node_phase"], ["junit_missing_expected_nodes"]
NO_TESTCASE, MISMATCH = ["junit_missing_testcase"], ["junit_phase_outcome_mismatch"]
COUNTS, EXIT = ["junit_counts_mismatch"], ["exit_code_result_mismatch"]
NO_TOTALS = (UNKNOWN,) * 4
_PHASES = ("setup", "call", "teardown")


def _third(*ends) -> list[tuple[str, str]]:
    return [(phase, end) for phase, end in zip(_PHASES, ends, strict=True) if end]


def _write_changed_group(directory: Path, label: str, phases, junit, *, counts=(), exit_code: int = 0,
        session: dict | None = None, session_exit: int | None = None, **exit_fields) -> dict:
    """The three nodes' rows in the timing file and testcases' elements in JUnit, each as given. Returns the exit record.

    counts are JUnit's totals, by default those of the testcases which are left.
    """
    _write_synthetic_meta(directory, run_scope="partial", selected_labels=[label])
    _write_synthetic_group(directory, label, exit_code=exit_code, passed=3)
    path, exit_path = directory / f"{label}.jsonl", directory / f"{label}-exit.json"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    kept = [r for r in rows[:-1] if r["type"] != "phase"]
    record = json.loads(exit_path.read_text(encoding="utf-8"))
    cases = []
    for nodeid, case, seen, testcases in zip(MATRIX_NODES, record["cases"], phases, junit or ((),) * 3, strict=True):
        kept += [{"type": "phase", "node_ref": _node_ref(nodeid), "phase": phase, "outcome": end, "duration_ms": 1.0}
            for phase, end in seen]
        if ("setup", "failed") in seen:
            next(r for r in kept if r["type"] == "test" and r["node_ref"] == _node_ref(nodeid)).update(operations=[], connections=[])
        for elements in testcases:
            outcome, error_phase = _junit_outcome(elements)
            cases.append({**case, "outcome": outcome, "elements": list(elements), **({"error_phase": error_phase} if error_phase else {})})
    totals = Counter(f"{r['phase']}:{r['outcome']}" for r in kept if r["type"] == "phase") | Counter()
    path.write_text("".join(json.dumps(r) + "\n" for r in [*kept, {**rows[-1], "phase_counts": {**totals, **(session or {})},
        "exitstatus": exit_code if session_exit is None else session_exit}]), encoding="utf-8")
    record.update({"receipt_sha256": _file_sha256(path), "cases": None if junit is None else cases,
        "counts": None if counts is None else _junit_counts(*(counts or (c["outcome"] for c in cases))), **exit_fields})
    exit_path.write_text(json.dumps({k: v for k, v in record.items() if v is not ...}), encoding="utf-8")
    return record


def _assert_totals(run: dict, record: dict, calls: str, totals) -> None:
    assert [n["call_outcome"] for n in run["nodes"]] == [{"p": "passed", "f": "failed", "-": None}[c] for c in calls]
    assert tuple(run["test_exit"][k] for k in ("passed", "failed", "setup_error", "skipped")) == totals
    assert run["sampling"]["skipped"] == totals[3]
    # The originals stay traceable whatever was made of them, and the exit is never rewritten.
    assert (run["test_exit"]["exit_code"], run["counts"], run["cases"]) == (record["exit_code"], record["counts"], record["cases"])


# The third node really ran as `ran`, which both receipts say of it. Then ONE of them is changed: `phases` are its rows in
# the timing file, `junit` its testcases' elements in JUnit, each with the totals which go with it; `counts` and `code` are
# JUnit's totals and the exit alone. `stages` are the effective calls, setup and teardown errors, None where the receipts
# contradict each other. `calls` are all three nodes'; `totals` the passed, failed, setup errors and skipped of the exit.
@pytest.mark.parametrize("label", ["candidate-0ms", "candidate-sampler-off"])
@pytest.mark.parametrize("ran,change,stages,reasons,calls,totals", [
    (PASS, {}, (3, 0, 0), [], "ppp", (3, 0, 0, 0)),
    (FAIL, {}, (3, 0, 0), [], "ppf", (2, 1, 0, 0)),
    (TWO_FAIL, {}, (3, 0, 1), ["teardown_errors:1"], "ppf", (2, 1, 1, 0)),
    # Missing from the timing file: JUnit still proves it, and contradicts nothing.
    (FAIL, {"phases": _third("passed", None, "passed")}, (3, 0, 0), MISSING_PHASE, "ppf", (2, 1, 0, 0)),
    (FAIL, {"phases": _third(None, None, "passed")}, (3, 0, 0), MISSING_PHASE, "ppf", (2, 1, 0, 0)),
    (PASS, {"phases": _third("passed", None, "passed")}, (3, 0, 0), MISSING_PHASE, "ppp", (3, 0, 0, 0)),
    (SETUP_FAIL, {"phases": _third(None, None, "passed")}, (2, 1, 0), [*MISSING_PHASE, "setup_errors:1", "partial_calls:2/3"],
        "pp-", (2, 0, 1, 0)),
    (TWO_FAIL, {"phases": _third("passed", None, "failed")}, (3, 0, 1), [*MISSING_PHASE, "teardown_errors:1"], "ppf", (2, 1, 1, 0)),
    # A failed teardown has a testcase of its own, which a lone failure cannot prove never to have been there.
    *((FAIL, {"phases": phases}, (3, 0, UNKNOWN), [*node, *MISSING_PHASE, "teardown_errors:unknown"], "ppf", (2, 1, UNKNOWN, 0))
        for phases, node in ((_third("passed", "failed", None), []), ([], ["missing_phase_nodes"]))),
    # Missing from JUnit, with the totals as they were or as they became: the timing file still proves it.
    *((FAIL, {"junit": [], **counts}, (3, 0, 0), LOST, "ppf", (2, 1, 0, 0))
        for counts in ({}, {"counts": ("passed", "passed", "failure")})),
    (PASS, {"junit": []}, (3, 0, 0), LOST, "ppp", (3, 0, 0, 0)),
    *((TWO_FAIL, {"junit": [left], **counts}, (3, 0, 1), [*NO_TESTCASE, "teardown_errors:1"], "ppf", (2, 1, 1, 0))
        for left in (["failure"], ["teardown_error"])
        for counts in ({}, {"counts": ("passed", "passed", "failure", "setup_error")})),
    (FAIL, {"junit": None, "counts": None}, (3, 0, 0), ["missing_junit_counts", "missing_junit_cases"], "ppf", (2, 1, 0, 0)),
    (FAIL, {"junit": None, "counts": ("passed", "passed")}, (3, 0, 0), ["missing_junit_cases"], "ppf", (2, 1, 0, 0)),
    # Missing from both: unknown, neither zero nor passed, unless the totals, the exit and the other nodes leave one answer.
    # Exit 1 needs a failure, and only this call can be it; exit 0 denies every one, and a skip stays possible.
    (FAIL, {"phases": _third("passed", None, "passed"), "junit": None, "counts": None}, (3, 0, 0),
        ["missing_junit_counts", "missing_junit_cases", *MISSING_PHASE], "ppf", (2, 1, 0, 0)),
    (PASS, {"phases": _third("passed", None, "passed"), "junit": []}, (UNKNOWN, 0, 0),
        [*LOST, *MISSING_PHASE, "calls_unknown:1"], "pp-", (UNKNOWN, 0, 0, UNKNOWN)),
    *((FAIL, {"phases": _third("passed", None, "passed"), "junit": [], **counts}, (3, 0, 0), [*LOST, *MISSING_PHASE], "ppf",
        (2, 1, 0, 0)) for counts in ({}, {"counts": ("passed", "passed", "failure")})),
    (PASS, {"phases": _third("passed", "passed", None), "junit": []}, (3, 0, 0), [*LOST, *MISSING_PHASE], "ppp", (UNKNOWN, 0, 0, UNKNOWN)),
    (TWO_FAIL, {"phases": _third("passed", "failed", None), "junit": [["failure"]]}, (3, 0, UNKNOWN),
        [*MISSING_PHASE, "teardown_errors:unknown"], "ppf", (2, 1, UNKNOWN, 0)),
    (TWO_FAIL, {"phases": _third("passed", "failed", None), "junit": [["failure"]], "counts": ("passed", "passed", "failure",
        "setup_error")}, (3, 0, 1), [*NO_TESTCASE, *MISSING_PHASE, "teardown_errors:1"], "ppf", (2, 1, 1, 0)),
    (TWO_FAIL, {"phases": _third("passed", None, "failed"), "junit": [["teardown_error"]]}, (3, 0, 1),
        [*MISSING_PHASE, "teardown_errors:1", "calls_unknown:1"], "pp-", (2, UNKNOWN, 1, 0)),
    # It failed, in a phase which nothing names, and a testcase with an error is neither a passed nor a skipped one.
    (FAIL, {"phases": [], "junit": []}, NOTHING, [*LOST, "missing_phase_nodes", *MISSING_PHASE, *UNPROVEN], "pp-", (2, UNKNOWN, UNKNOWN, 0)),
    # Contradicted: that node is unknown whichever of the two is right, and the other two are not touched.
    *((FAIL, {"junit": junit}, None, MISMATCH, "pp-", NO_TOTALS)
        for junit in ([[]], [["skipped"]], [["setup_error"]], [["failure"], ["teardown_error"]])),
    (FAIL, {"junit": [["failure"]] * 2}, None, ["junit_duplicate_nodes", *MISMATCH], "pp-", NO_TOTALS),
    (FAIL, {"junit": [[]], "counts": ("passed", "passed", "failure")}, None, MISMATCH, "pp-", NO_TOTALS),
    (FAIL, {"junit": [[]], "counts": None}, None, ["missing_junit_counts", *MISMATCH], "pp-", NO_TOTALS),
    (PASS, {"junit": [["failure"]]}, None, [*MISMATCH, *EXIT], "pp-", NO_TOTALS),
    *((FAIL, {"phases": phases}, None, MISMATCH, "pp-", NO_TOTALS) for phases in (_third(*PASS), _third("passed", "passed", None))),
    (PASS, {"phases": _third(*FAIL)}, None, [*MISMATCH, *EXIT], "pp-", NO_TOTALS),
    # Rows which are no execution's, with and without a repeated phase; an equal repetition contradicts no call.
    (FAIL, {"phases": [*_third(*FAIL), ("call", "passed")]}, None, ["duplicate_node_phase", "impossible_node_phases"], "pp-", NO_TOTALS),
    (SETUP_FAIL, {"phases": _third("failed", "failed", "passed")}, None, ["impossible_node_phases"], "pp-", NO_TOTALS),
    (FAIL, {"phases": [*_third(*FAIL), ("call", "failed")]}, None, ["duplicate_node_phase"], "ppf", (2, 1, 0, 0)),
    # JUnit's totals alone: too many of one outcome leave every testcase with it unproven, one too few of it none.
    (PASS, {"counts": ("passed", "passed", "failure")}, None, [*COUNTS, *EXIT], "---", NO_TOTALS),
    (FAIL, {"counts": ("passed",) * 3}, None, COUNTS, "pp-", NO_TOTALS),
    (PASS, {"counts": ("passed",) * 4}, None, COUNTS, "ppp", NO_TOTALS),
    # The exit alone: 0 denies the failed node, 1 denies that all of them passed, without saying which.
    (FAIL, {"code": 0}, None, EXIT, "pp-", NO_TOTALS),
    (PASS, {"code": 1}, None, EXIT, "---", NO_TOTALS),
    (PASS, {"code": 1, "junit": []}, None, [*LOST, *EXIT], "pp-", NO_TOTALS),
    (PASS, {"code": 1, "phases": _third("passed", None, "passed")}, None, EXIT, "pp-", NO_TOTALS),
])
def test_matrix_two_receipts_are_compared_node_by_node(tmp_path, label, ran, change, stages, reasons, calls, totals):
    seen = _third(*ran)
    own = change["junit"] if "junit" in change else _junit_testcases(dict(seen))
    record = _write_changed_group(tmp_path, label, [_third(*PASS), _third(*PASS), change.get("phases", seen)],
        None if own is None else [[()], [()], own], counts=change.get("counts", ()), exit_code=change.get("code", int("failed" in ran)))
    if own is None:  # the original test's own rollback properties are in JUnit as well
        reasons = [*reasons, f"missing_rollback_evidence:{MATRIX_NODES[0].split('::')[-1]}"]
    summary = summarize_matrix_run(tmp_path)
    run = summary["runs"][0]
    sampling, refused = run["sampling"], stages is None
    assert run["run_binding"]["trust"] == ("untrusted" if refused else "bound")
    assert sampling["reasons"] == reasons and sampling["complete"] is not bool(reasons)
    assert run["run_binding"]["reasons"] == ([r for r in reasons if r not in LOST and not r.startswith("missing_junit")
        and r != "junit_duplicate_nodes"] if refused else [])
    assert (sampling["effective_calls"], sampling["setup_errors"], sampling["teardown_errors"]) == (stages or NOTHING)
    _assert_totals(run, record, calls, totals)
    if refused:
        _assert_unread(summary, label)
    elif label == "candidate-sampler-off":  # the controls follow the same calls
        assert [c["established"] for c in summary["controls"]] == [c != "-" for c in calls]
        unproven = ["not_called"] if ran == SETUP_FAIL else ["call_unknown"]
        assert [c["reasons"] for c in summary["controls"]] == [unproven if c == "-" else [] for c in calls]


WHOLE, FAILED, TWICE = (_third(*PASS), [()]), (_third(*FAIL), [["failure"]]), (_third(*TWO_FAIL), [["failure"], ["teardown_error"]])
LOCAL = [(_third(*PASS), []), WHOLE, (_third(*FAIL), [()])]  # only the timing file has the first node, and the third one disagrees
OTHERS = [FAILED, FAILED, (_third(*SETUP_FAIL), [["failure"]])]
ONLY_ROWS = [(_third(*PASS), []), WHOLE, FAILED]
NO_CALL = (_third("passed", None, "passed"), [])  # its call and its testcase are lost
NEITHER = ([], [])
ONE_FAILED = {"counts": ("passed", "passed", "failure")}


# Each node's rows in the timing file and testcases' elements in JUnit, more than one of them changed. `found` are the
# effective calls, setup and teardown errors of a bound group, or the reasons which refuse it. The exit is 1 unless changed.
@pytest.mark.parametrize("nodes,change,found,calls,totals", [
    # One of two nodes failed, and nothing says which: the group's totals are certain, neither node's call is.
    ([NO_CALL, NO_CALL, WHOLE], ONE_FAILED, (3, 0, 0), "--p", (2, 1, 0, 0)),
    ([NO_CALL, NO_CALL, WHOLE], {}, (UNKNOWN, 0, 0), "--p", (UNKNOWN, UNKNOWN, 0, UNKNOWN)),  # the other one may be skipped
    ([NO_CALL, NO_CALL, WHOLE], {"exit_code": 0}, (UNKNOWN, 0, 0), "--p", (UNKNOWN, 0, 0, UNKNOWN)),
    ([NO_CALL, NO_CALL, WHOLE], {"exit_code": 0, "counts": ("passed",) * 3}, (3, 0, 0), "ppp", (3, 0, 0, 0)),
    *(([NO_CALL, other, WHOLE], {"exit_code": 0, **ONE_FAILED}, EXIT, "--p", NO_TOTALS) for other in (NO_CALL, FAILED)),
    # Neither receipt has a row of the third node: the totals may be another one's, so they prove neither it nor the group.
    ([WHOLE, WHOLE, NEITHER], {"exit_code": 0, "counts": ("passed",) * 3}, (UNKNOWN, 0, 0), "pp-", (UNKNOWN, 0, 0, UNKNOWN)),
    ([WHOLE, WHOLE, NEITHER], ONE_FAILED, NOTHING, "pp-", (2, UNKNOWN, UNKNOWN, 0)),
    ([NO_CALL, WHOLE, NEITHER], {"exit_code": 0, "counts": ("passed",) * 3}, (UNKNOWN, 0, 0), "-p-", (UNKNOWN, 0, 0, UNKNOWN)),
    # Another node's failure already explains the exit, and an exit other than 0 and 1 explains nothing.
    ([NO_CALL, FAILED, WHOLE], {}, (UNKNOWN, 0, 0), "-fp", (UNKNOWN, UNKNOWN, 0, UNKNOWN)),
    ([NO_CALL, FAILED, WHOLE], ONE_FAILED, (3, 0, 0), "pfp", (2, 1, 0, 0)),
    ([NO_CALL, WHOLE, WHOLE], {"exit_code": 2}, (UNKNOWN, 0, 0), "-pp", (UNKNOWN, UNKNOWN, 0, UNKNOWN)),
    # Nor do two exits which differ: either may be wrong.
    ([NO_CALL, WHOLE, WHOLE], {"session_exit": 0}, ["session_exit_mismatch"], "-pp", (UNKNOWN, UNKNOWN, 0, UNKNOWN)),
    # Exit 1, one node's call missing from the timing file, another node from JUnit, and the other receipt passed each.
    ([(NO_CALL[0], [()]), WHOLE, (_third(*PASS), [])], {}, EXIT, "-p-", NO_TOTALS),
    # Each source alone has a place for the second failure, the first node's lost testcase or the second one's lost
    # rows, but not the same one: together nothing adds up to these totals.
    ([(_third("passed", "passed", None), [["teardown_error"]]), (_third("passed", None, None), [()]), WHOLE],
        {"counts": ("passed", "passed", "failure", "setup_error")}, COUNTS, "ppp", NO_TOTALS),
    ([(_third("passed", "passed", None), [["teardown_error"]]), (_third("passed", None, None), [()]), WHOLE],
        {}, (3, 0, 1), "ppp", (2, 0, 1, 0)),
    # Losses on both sides which do have a common solution, with the older and the newer totals.
    *(([(_third("passed", None, "passed"), [["failure"]]), (_third(*TWO_FAIL), [["teardown_error"]]), (_third(*PASS), [])],
        counts, (3, 0, 1), "ffp", (1, 2, 1, 0)) for counts in ({}, {"counts": ("passed", "failure", "failure", "setup_error")})),
    ([(_third(*TWO_FAIL), [["failure"]]), (_third(*TWO_FAIL), [["teardown_error"]]), TWICE], {}, (3, 0, 3), "fff", (0, 3, 3, 0)),
    # Another execution's timing file, by its ID, its hash, or, without the hash, its version: no comparison at all.
    *((OTHERS, other, reasons, "fff", (0, 3, 0, 0)) for other, reasons in (
        ({"run_id": "e" * 32, "receipt_sha256": "0" * 64}, ["run_id_mismatch", "receipt_sha256_mismatch"]),
        ({"run_id": "e" * 32}, ["run_id_mismatch"]), ({"receipt_sha256": "0" * 64}, ["receipt_sha256_mismatch"]),
        ({"receipt_sha256": ..., "pg_server_version_num": 160015}, ["exit_receipt_sha256_missing", "exit_pg_version_mismatch"]))),
    # Another exit is no other execution: the rows are compared as they are beside any other file without its hash.
    (OTHERS, {"receipt_sha256": ..., "session_exit": 0}, ["exit_receipt_sha256_missing", "session_exit_mismatch", *MISMATCH], "ff-", NO_TOTALS),
    (LOCAL, {"run_id": "e" * 32}, ["run_id_mismatch"], "-pp", (2, UNKNOWN, UNKNOWN, 0)),  # the lost node is what failed
    # This very file: one disputed node, and the other ones keep what either receipt alone proves.
    (LOCAL, {}, MISMATCH, "pp-", NO_TOTALS),
    # Without the hash it may be another one's, so its rows prove nothing beside a contradiction.
    (LOCAL, {"receipt_sha256": ...}, ["exit_receipt_sha256_missing", *MISMATCH], "-p-", NO_TOTALS),
    # A session which has fewer rows of a kind than the file denies each of these; one which has more denies none.
    (ONLY_ROWS, {"session": {"call:passed": 1}}, ["phase_counts_mismatch"], "-pf", (UNKNOWN, UNKNOWN, 0, UNKNOWN)),
    (ONLY_ROWS, {"session": {"call:passed": 3}}, ["phase_counts_mismatch"], "ppf", (2, 1, 0, 0)),
])
def test_matrix_losses_and_contradictions_across_nodes_have_one_answer(tmp_path, nodes, change, found, calls, totals):
    label, phases = "candidate-0ms", [seen for seen, _ in nodes]
    record = _write_changed_group(tmp_path, label, phases, [junit for _, junit in nodes], **{"exit_code": 1, **change})
    reasons = found if isinstance(found, list) else []
    summary = summarize_matrix_run(tmp_path)
    run = summary["runs"][0]
    assert run["run_binding"]["trust"] == ("untrusted" if reasons else "bound")
    assert run["run_binding"]["reasons"] == reasons
    assert tuple(run["sampling"][k] for k in ("effective_calls", "setup_errors", "teardown_errors")) == (NOTHING if reasons else found)
    _assert_totals(run, {k: v for k, v in record.items() if v is not ...}, calls, totals)
    if reasons:
        _assert_unread(summary, label)
    else:  # every lost row and testcase is named
        lost = {"missing_node_phase": any(len(seen) < 3 for seen in phases), "missing_phase_nodes": [] in phases,
            "junit_missing_expected_nodes": any(not junit for _, junit in nodes),
            "junit_missing_testcase": any(dict(seen).get("teardown") == "failed" and len(junit) == 1 for seen, junit in nodes)}
        assert {name: name in run["sampling"]["reasons"] for name in lost} == lost
        assert (f"calls_unknown:{calls.count('-')}" in run["sampling"]["reasons"]) is ("-" in calls)


@pytest.mark.parametrize("source,change", {
    "this file": {}, "no hash": {"receipt_sha256": ...}, "neither": {"receipt_sha256": ..., "run_id": ...},
    "no hash, other version": {"receipt_sha256": ..., "pg_server_version_num": 160015},
    "other hash": {"receipt_sha256": "0" * 64}, "other ID": {"run_id": "e" * 32}}.items())
def test_matrix_lost_rows_source_and_exits_together_prove_only_what_a_node_has(tmp_path, source, change):
    """Three passed nodes by the totals. Every loss of rows, with every source of the file and every pair of exits."""
    only_rows, label, foreign = (_third(*PASS), []), "candidate-sampler-off", source.startswith("other")
    for number, (nodes, code, session) in enumerate(itertools.product(
            ([WHOLE] * 3, [WHOLE, WHOLE, NEITHER], [WHOLE, only_rows, NEITHER], [only_rows] * 3, [NEITHER] * 3), (0, 1), (0, 1))):
        directory = tmp_path / str(number)
        directory.mkdir()
        record = _write_changed_group(directory, label, [seen for seen, _ in nodes], [junit for _, junit in nodes],
            counts=("passed",) * 3, exit_code=code, session_exit=session, **change)
        summary = summarize_matrix_run(directory)
        run, disputed = summary["runs"][0], code != session and not foreign
        refused = [reason for reason in run["run_binding"]["reasons"] if not reason.endswith("_missing")]
        # Two exits which differ deny nothing. One which is this execution's own, 1, denies three passed nodes: not the ones
        # which both files of it have, if there is another one which can have failed.
        denied = code == 1 and not disputed
        assert ("exit_code_result_mismatch" in refused, "session_exit_mismatch" in refused) == (denied, code != session), (source, number)
        # A row proves its own node: JUnit's always, the timing file's if the file is this one or nothing is refused.
        proving = source == "this file" or not refused
        twice = source == "this file" and nodes != [WHOLE] * 3
        calls = "".join("p" if (twice and junit if denied else junit or seen and proving) else "-" for seen, junit in nodes)
        whole = not denied and "-" not in calls
        assert [n["call_outcome"] for n in run["nodes"]] == [{"p": "passed", "-": None}[c] for c in calls], (source, number)
        assert (run["test_exit"]["passed"], run["test_exit"]["exit_code"]) == (3 if whole else UNKNOWN, code), (source, number)
        assert run["counts"] == record["counts"] and run["cases"] == record["cases"]
        assert [c["established"] for c in summary["controls"]] == [UNKNOWN if refused else c == "p" for c in calls]


@pytest.mark.parametrize("label", ["candidate-controls", "sampling-failure", "candidate-sampler-off", "baseline-4ms-rollback",
    "candidate-unloaded"])
def test_matrix_untrusted_group_establishes_no_control(tmp_path, label):
    group = {"exit_code": 1, "passed": 0, "failed": 1} if label == "baseline-4ms-rollback" else {}
    assert all(c["established"] is True for c in _summarize_one(tmp_path / "trusted", label, **group)["controls"])
    fields = {"exit_code": ...} if label == "candidate-unloaded" else {"run_id": "e" * 32}
    _assert_unread(_summarize_one(tmp_path / "untrusted", label, **group, exit_fields=fields), label)
    # An exit code its own JUnit contradicts, with or without the probe; the code itself is kept.
    other = 1 - group.get("exit_code", 0)
    for gone in ((), ("counts",), ("cases",)):  # one JUnit field is enough
        summary = _summarize_one(tmp_path / "-".join(("other-exit", *gone)), label,
            **{**group, "exit_code": other, "exit_fields": dict.fromkeys(gone)})
        _assert_unread(summary, label)
        assert "exit_code_result_mismatch" in summary["runs"][0]["run_binding"]["reasons"]
        assert summary["test_exit_summary"]["by_label"] == {label: other}


def test_matrix_run_killed_by_the_runner_is_the_only_timeout(tmp_path, monkeypatch):
    def killed(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", killed)
    source = SimpleNamespace(root=ROOT, sha=CANDIDATE_SHA, tree="3" * 40, differences=list)
    args = SimpleNamespace(python=sys.executable, dsn="unused", max_cpu_psi=None, wait_quiet_seconds=0)
    record = _run_matrix_group(MATRIX_GROUP_BY_LABEL["candidate-0ms"], {"head": "deadbeef", "sources": {"candidate": source}},
        tmp_path, args, {})
    assert (record["exit_code"], record["timed_out"], record["counts"]) == (None, True, None)
    assert json.loads((tmp_path / "candidate-0ms-exit.json").read_text(encoding="utf-8"))["timed_out"] is True


def test_matrix_pg_version_needs_the_groups_own_bound_receipt(tmp_path):
    labels = ["baseline-0ms", "candidate-0ms"]
    for name, exit_fields, reason in (
        ("exit-without-id", {"run_id": None}, "exit_run_id_missing"),
        ("other-source", {"source": BASELINE_SHA}, "identity_mismatch"),
    ):
        directory = tmp_path / name
        _write_synthetic_meta(directory, run_scope="partial", selected_labels=labels)
        _write_synthetic_group(directory, "baseline-0ms", passed=3)
        _write_synthetic_group(directory, "candidate-0ms", passed=3, exit_fields=exit_fields)
        rc, summary = _summarize_cli(directory)
        (pair,) = summary["paired_comparisons"]
        assert rc == 1 and pair["pg_version_matched"] is None, name
        assert reason in pair["unknown_reasons"]["candidate-0ms"], (name, pair)

    # Bound receipts whose connections could not report a version stay unknown as well.
    unread = tmp_path / "unread"
    _write_synthetic_meta(unread, run_scope="partial", selected_labels=labels)
    _write_synthetic_group(unread, "baseline-0ms", passed=3)
    _write_synthetic_group(unread, "candidate-0ms", passed=3, pg_server_version_num=None)
    rc, summary = _summarize_cli(unread)
    (pair,) = summary["paired_comparisons"]
    assert rc == 1 and pair["pg_version_matched"] is None
    assert pair["unknown_reasons"] == {"candidate-0ms": ["no_connection_version"]}
    assert summary["runs"][1]["run_binding"]["proven"] is True

    # A whole older matrix is not complete, yet each group stays readable with its original exit.
    legacy = tmp_path / "legacy"
    _populate_full_synthetic_matrix(legacy, baseline_4ms_exit_code=1, legacy=True)
    meta = json.loads((legacy / "run-meta.json").read_text(encoding="utf-8"))
    meta["pg_server_version_num"] = meta.pop("preflight_pg_server_version_num")
    (legacy / "run-meta.json").write_text(json.dumps(meta), encoding="utf-8")
    rc, summary = _summarize_cli(legacy)
    assert rc == 1 and summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["sampling_completeness"]["paired_pg_version_unknown_delays"] == ["0ms", "2ms", "4ms"]
    assert summary["sampling_completeness"]["measurement_complete"] is True
    assert {c["pg_server_version_num"] for c in summary["matrix_cells"]} == {None}
    for label, exit_code in (("baseline-4ms", 1), ("candidate-4ms", 0)):
        (legacy / SUMMARY_NAME).unlink()
        rc, summary = _summarize_cli(legacy, label)
        assert rc == 0 and summary["test_exit_summary"]["by_label"] == {label: exit_code}
        run = summary["runs"][0]
        assert run["pg_server_version_num"] is None and run["exit_pg_server_version_num"] == 160009

    # An unpaired group without a version leaves the pairs matched but not the full matrix complete.
    unpaired = tmp_path / "unpaired"
    _populate_full_synthetic_matrix(unpaired)
    _write_synthetic_group(unpaired, "candidate-controls", passed=3, pg_server_version_num=None)
    rc, summary = _summarize_cli(unpaired)
    assert rc == 1 and all(p["pg_version_matched"] for p in summary["paired_comparisons"])
    assert summary["sampling_completeness"]["pg_version_unknown_labels"] == ["candidate-controls"]
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


# What the probe patches when it loads, as empty stand-ins.
STAND_IN_PRODUCT_CLASSES = {
    "modules/listing/application/native_intake_assisted_entry_history.py": {
        "NativeAssistedEntryHistory": ("committed_result_with_command",)},
    "modules/listing/application/native_intake_parser.py": {"NativeIntakeParserOwner": ("admit", "_confirm")},
    "modules/listing/application/native_intake_parser_input.py": {
        "NativeParserManualInputReader": ("read", "current_authority")},
    "modules/listing/application/native_intake_parser_prerequisites.py": {
        "NativeParserAdmissionPrerequisites": ("verify",)},
    "modules/listing/application/native_intake_pending_commands.py": {
        "NativeIntakeCommandBudget": ("__init__",),
        "NativeIntakePendingCommands": ("require_clear", "terminal_closure")},
    "shared/infrastructure/persistence/job_queue.py": {"DurableJobQueue": ("enqueue",)},
}


def _stand_in_product_classes() -> dict[str, str]:
    return {path: "".join(f"class {name}:\n" + "".join(f"    def {method}(self, *a, **k): pass\n" for method in methods)
        for name, methods in classes.items()) for path, classes in STAND_IN_PRODUCT_CLASSES.items()}


# Versions per connection, by group: the preflight in this test always answers 160009.
STAND_IN_SERVER_VERSIONS = {
    "baseline-0": [160015], "candidate-0": [160016],  # all three differ
    "baseline-2": [160009, 160015], "candidate-2": [160009],  # one group met two servers
    "baseline-4": [160015], "candidate-4": [160015],  # agree with each other, not with the preflight
}
STAND_IN_OBSERVED_TESTS = '''
from pathlib import Path
from types import SimpleNamespace
from shared.infrastructure.persistence.job_queue import DurableJobQueue
def admit():
    with PROBE.observe("parser_admit"):
        DurableJobQueue().enqueue(SimpleNamespace(job_type="native-intake-parser"))
@pytest.fixture(autouse=True)
def observed(request):
    global PROBE
    group = f"{Path('product.txt').read_text()}-{request.config.getoption('parser_timing_delay_ms'):g}"
    PROBE = request.config.pluginmanager.get_plugin("parser-timing-receipts").probe
    with PROBE.observe("parser_admit"):
        for version in VERSIONS[group]:
            info = SimpleNamespace(backend_pid=1, server_version=version)
            connection = type("Connection", (), {"info": info})()
            PROBE.execute(lambda *a: None, SimpleNamespace(connection=connection), "SELECT 1")
'''


def test_matrix_runner_binds_each_group_to_its_own_run_and_measured_version(tmp_path, monkeypatch):
    """Through the real runner, plugin and pytest: receipt writing, then pairing."""
    repo = tmp_path / "repo"
    _commit_matrix_repository(repo, monkeypatch,
        f"MODE = 'normal'\nVERSIONS = {STAND_IN_SERVER_VERSIONS!r}\n" + STAND_IN_PRODUCT_TESTS + STAND_IN_OBSERVED_TESTS,
        _stand_in_product_classes())
    monkeypatch.setattr(sys.modules[__name__], "_postgresql_preflight", lambda *_: {"server_version_num": 160009})

    def run(name, *labels):
        # Nothing listens on port 1: the sampler records that, and no database is involved.
        assert run_matrix_cli(["--output-dir", str(tmp_path / name), "--archive-root", str(tmp_path / f"{name}-src"),
            "--repo", str(repo), "--dsn", "postgresql://u@127.0.0.1:1/x", *labels]) == 1
        return tmp_path / name

    pairs = [f"{variant}-{delay}ms" for delay in (0, 2, 4) for variant in ("baseline", "candidate")]
    first = run("first", *pairs)
    summary = json.loads((first / SUMMARY_NAME).read_text(encoding="utf-8"))
    assert summary["audit"]["forbidden_hits"] == [] and summary["preflight_pg_server_version_num"] == 160009
    exits = {label: json.loads((first / f"{label}-exit.json").read_text(encoding="utf-8")) for label in pairs}
    assert {label: (rec["exit_code"], rec["timed_out"]) for label, rec in exits.items()} == dict.fromkeys(pairs, (0, False))
    assert {label: rec["pg_server_version_num"] for label, rec in exits.items()} == {
        "baseline-0ms": 160015, "candidate-0ms": 160016, "baseline-2ms": None, "candidate-2ms": 160009,
        "baseline-4ms": 160015, "candidate-4ms": 160015}
    assert len({rec["run_id"] for rec in exits.values()}) == len(pairs)
    for label, rec in exits.items():
        content = (first / f"{label}.jsonl").read_bytes()
        assert json.loads(content.splitlines()[0]) == {"type": "run", "run_id": rec["run_id"]}
        assert rec["receipt_sha256"] == hashlib.sha256(content).hexdigest()
    assert [p["pg_version_matched"] for p in summary["paired_comparisons"]] == [False, None, True]
    assert summary["paired_comparisons"][1]["unknown_reasons"] == {"baseline-2ms": ["mixed_connection_versions"]}
    assert summary["runs"][pairs.index("baseline-2ms")]["receipt_pg_server_versions"] == [160009, 160015]
    assert all(r["run_binding"]["proven"] for r in summary["runs"])

    # A second launch of one group: identical label, commits, probe, nodes, version and result.
    second = run("second", "candidate-4ms")
    mixed = _copy_batch(first, tmp_path / "mixed", receipts_from=second, label="candidate-4ms")
    rc, summary = _summarize_cli(mixed, "baseline-4ms", "candidate-4ms")
    (pair,) = summary["paired_comparisons"]
    assert rc == 1 and pair["pg_version_matched"] is None
    assert pair["unknown_reasons"] == {"candidate-4ms": ["run_id_mismatch", "receipt_sha256_mismatch"]}
    assert summary["test_exit_summary"]["by_label"] == {"baseline-4ms": 0, "candidate-4ms": 0}


def _as_legacy(directory: Path, label: str) -> None:
    """The same execution's receipts as they were written before run IDs."""
    timing, exit_path = directory / f"{label}.jsonl", directory / f"{label}-exit.json"
    rows = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    timing.write_text("".join(json.dumps({k: v for k, v in row.items() if k != "connections"}) + "\n"
        for row in rows if row["type"] != "run"), encoding="utf-8")
    record = json.loads(exit_path.read_text(encoding="utf-8"))
    exit_path.write_text(json.dumps({k: v for k, v in record.items() if k not in ("run_id", "receipt_sha256")}),
        encoding="utf-8")


def test_matrix_failed_call_moved_to_another_node_is_another_batch(tmp_path, monkeypatch):
    """Real pytest: every teardown fails, and one node's call too. Only which node differs, so all totals agree."""
    repo, label, labels = tmp_path / "repo", "candidate-4ms", ["baseline-4ms", "candidate-4ms"]
    _commit_matrix_repository(repo, monkeypatch, "import os\nMODE = os.environ['STAND_IN_MODE']\n"
        f"VERSIONS = {STAND_IN_SERVER_VERSIONS!r}\n" + STAND_IN_PRODUCT_TESTS + STAND_IN_OBSERVED_TESTS,
        _stand_in_product_classes())
    monkeypatch.setattr(sys.modules[__name__], "_postgresql_preflight", lambda *_: {"server_version_num": 160009})
    for mode in ("call_and_teardown_failure", "failed_call_moved"):
        monkeypatch.setenv("STAND_IN_MODE", mode)
        assert run_matrix_cli(["--output-dir", str(tmp_path / mode), "--archive-root", str(tmp_path / f"{mode}-src"),
            "--repo", str(repo), "--dsn", "postgresql://u@127.0.0.1:1/x", *labels]) == 1
    first, second = tmp_path / "call_and_teardown_failure", tmp_path / "failed_call_moved"
    counts = {"passed": 0, "failure": 1, "setup_error": 3, "skipped": 0}
    for legacy in (False, True):
        # Each batch on its own: every node keeps its own call, error, enqueue and rollback evidence.
        for source, calls, errors in (
            (first, ["passed", "failed", "passed"], ["AssertionError", "ValueError", "AssertionError"]),
            (second, ["failed", "passed", "passed"], ["AssertionError"] * 3),
        ):
            whole = _copy_batch(source, tmp_path / f"{source.name}-{legacy}")
            if legacy:
                _as_legacy(whole, label)
            _, summary = _summarize_cli(whole)
            run, (pair,) = summary["runs"][1], summary["paired_comparisons"]
            assert run["counts"] == counts and run["exit_code"] == 1
            assert run["run_binding"]["trust"] == ("single_only" if legacy else "bound")
            assert pair["pg_version_matched"] is (None if legacy else True)
            assert [n["call_outcome"] for n in run["nodes"]] == calls
            assert [n["case_error_class"] for n in run["nodes"]] == errors
            assert (run["nodes"][0]["rollback"], run["nodes"][0]["parser_enqueue_completed"]) == ("unchanged", True)
            assert not {r for r in run["sampling"]["reasons"] if r.startswith(("junit_", "missing_rollback"))}
        # The first batch's exit and JUnit beside the second batch's timing.
        crossed = _copy_batch(first, tmp_path / f"crossed-{legacy}", receipts_from=second, label=label)
        if legacy:
            _as_legacy(crossed, label)
        rc, summary = _summarize_cli(crossed)
        _assert_unread(summary, label)
        run, (pair,) = summary["runs"][1], summary["paired_comparisons"]
        assert rc == 1 and pair["pg_version_matched"] is None
        assert ("junit_phase_outcome_mismatch" in run["run_binding"]["reasons"]) is legacy
        assert run["counts"] == counts and run["exit_code"] == 1  # the exit receipt's own evidence is kept
        # The second node's own call failed in the one and passed in the other, which counts only if they may be one
        # execution's; a lone teardown error never says.
        assert [n["call_outcome"] for n in run["nodes"]] == [None, None if legacy else "failed", None]


def _tooling_receipt(*, drop_run: str | None = None, drop_everywhere: str | None = None, add: str | None = None) -> dict:
    """Whole-file receipt fields with one named node removed from, or added to, the run."""
    whole = [{"classname": classname, "name": name} for classname, name in _whole_tooling_file()]
    collected = [c for c in whole if c["name"] != drop_everywhere]
    cases = [{**c, "outcome": "passed", "properties": {}} for c in collected if c["name"] != drop_run]
    if add:
        cases.append({**whole[0], "name": add, "outcome": "passed", "properties": {}})
    return {"cases_override": cases, "exit_fields": {"collected_cases": collected,
        "counts": {"passed": len(cases), "failure": 0, "setup_error": 0, "skipped": 0}}}


def test_matrix_tooling_group_is_complete_only_as_the_whole_passing_file(tmp_path):
    summary = _summarize_one(tmp_path / "whole", "tooling")
    run = summary["runs"][0]
    assert run["sampling"]["complete"] is True and summary["sampling_completeness"]["selected_scope_complete"] is True
    assert run["test_exit"]["passed"] == len(_whole_tooling_file()) > 100
    assert TOOLING_6MS_CONTROL in {case["name"] for case in run["cases"]}
    this_test = "test_matrix_tooling_group_is_complete_only_as_the_whole_passing_file"
    control = "tooling_6ms_control_not_passed"
    counterexamples = {
        "exit-one": ({"exit_code": 1, "failed": 1}, {"tooling_exit_not_zero:1"}),
        "timeout": ({"exit_code": None, "exit_fields": {"timed_out": True}}, {"process_timeout"}),
        "no-exit-code": ({"exit_code": None}, {"exit_code_unknown"}),
        "missing-node": (_tooling_receipt(drop_run=this_test), {"tooling_missing_nodes:1", "calls_unknown:1"}),
        "missing-6ms": (_tooling_receipt(drop_run=TOOLING_6MS_CONTROL), {"tooling_missing_nodes:1", control, "calls_unknown:1"}),
        # A second result for the control: the first one which passed does not speak for it.
        "6ms-twice": (_tooling_receipt(add=TOOLING_6MS_CONTROL),
            {"junit_duplicate_nodes", "tooling_unexpected_nodes:1", control, *UNPROVEN}),
        # The file no longer defining the control is not a reason to stop requiring it.
        "6ms-not-collected": (_tooling_receipt(drop_everywhere=TOOLING_6MS_CONTROL), {control}),
        "unexpected-node": (_tooling_receipt(add="test_not_in_this_file"), {"tooling_unexpected_nodes:1"}),
        "no-collection": ({"exit_fields": {"collected_cases": None}}, {"tooling_collection_unknown"}),
        "unreadable-collection": ({"exit_fields": {"collected_cases": [{"classname": None, "name": this_test}]}},
            {"exit_schema:.collected_cases[].classname", "tooling_collection_unknown"}),
        # Nothing was recomputed from absent cases: no node is called missing, failed or not run.
        "no-cases": ({"exit_fields": {"cases": None}}, {"missing_junit_cases"}),
        "no-counts": ({"exit_fields": {"counts": None}}, {"missing_junit_counts"}),
    }
    for name, (group, expected) in counterexamples.items():
        summary = _summarize_one(tmp_path / name, "tooling", **group)
        assert set(summary["runs"][0]["sampling"]["reasons"]) == expected, name
        assert summary["runs"][0]["exit_code"] == group.get("exit_code", 0), name
        assert summary["sampling_completeness"]["measurement_complete"] is False, name
        assert summary["sampling_completeness"]["selected_scope_complete"] is False, name
    # Without an external database the control is skipped, which is not a pass; JUnit does not say in which phase.
    skipped = _tooling_receipt()
    next(c for c in skipped["cases_override"] if c["name"] == TOOLING_6MS_CONTROL)["outcome"] = "skipped"
    skipped["exit_fields"]["counts"].update(passed=len(_whole_tooling_file()) - 1, skipped=1)
    summary = _summarize_one(tmp_path / "skipped-6ms", "tooling", **skipped)
    assert set(summary["runs"][0]["sampling"]["reasons"]) == {"skipped_cases:1", "calls_unknown:1", control}
    # A failed test whose teardown fails too is still one collected node.
    both = _tooling_receipt()
    last = both["cases_override"][-1]
    last["outcome"] = "failure"
    both["cases_override"].append({**last, "outcome": "setup_error", "error_phase": "teardown"})
    both["exit_fields"]["counts"].update(passed=len(_whole_tooling_file()) - 1, failure=1, setup_error=1)
    summary = _summarize_one(tmp_path / "failed-twice", "tooling", exit_code=1, **both)
    assert set(summary["runs"][0]["sampling"]["reasons"]) == {"tooling_exit_not_zero:1", "teardown_errors:1"}
    unread = _summarize_one(tmp_path / "unloaded", "candidate-unloaded", exit_fields={"cases": None})["controls"]
    assert [(c["established"], c["reasons"]) for c in unread] == [(False, ["call_unknown"])] * 3
    # Some unreadable cases: the control may be among them.
    for field, wrong, rejected in (("outcome", "other", "outcome"), ("elements", ["other"], "elements[]")):
        partial = _tooling_receipt()
        next(c for c in partial["cases_override"] if c["name"] == TOOLING_6MS_CONTROL)[field] = wrong
        run = _summarize_one(tmp_path / f"partial-{field}", "tooling", **partial)["runs"][0]
        assert set(run["sampling"]["reasons"]) == {f"exit_schema:.cases[].{rejected}", "malformed_junit_cases"}
        assert run["test_exit"]["passed"] == run["test_exit"]["failed"] == UNKNOWN
    # Product groups keep a non-zero exit apart from measurement completeness.
    summary = _summarize_one(tmp_path / "product", "baseline-4ms", exit_code=1, passed=0, failed=3)
    assert summary["runs"][0]["exit_code"] == 1 and summary["runs"][0]["sampling"]["complete"] is True


def _source_comparisons(source: str, nodeid: str) -> set[str] | None:
    """Every comparison written in the named test, or None when this source does not define it."""
    name = nodeid.split("::")[-1].split("[")[0]
    found = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name]
    return {ast.unparse(n) for n in ast.walk(found[0]) if isinstance(n, ast.Compare)} if found else None


def test_matrix_rollback_label_follows_the_original_tests_own_state_comparison(tmp_path):
    summary = _summarize_one(tmp_path / "controls", "candidate-controls")
    rollback = {n["node_ref"]: n["rollback"] for n in summary["runs"][0]["nodes"]}
    assert summary["runs"][0]["exit_code"] == 0
    assert rollback == {_node_ref(CONTROL_NODES[0]): "not_observed", _node_ref(_PURE_RETURN_NODE): "not_observed",
        _node_ref(_LOCK_WAIT_NODE): "asserted_by_original_test"}
    # The same comparison proves nothing when the test did not pass.
    summary = _summarize_one(tmp_path / "failed", "baseline-0ms", exit_code=1, passed=2, failed=1)
    assert [n["rollback"] for n in summary["runs"][0]["nodes"]] == [
        "asserted_by_original_test", "asserted_by_original_test", "not_observed"]
    # The dedicated control keeps its own evidence and label.
    assert BASELINE_4MS_ROLLBACK_NODE not in PERSISTED_STATE_ASSERTIONS
    summary = _summarize_one(tmp_path / "dedicated", "baseline-4ms-rollback", exit_code=1, passed=0, failed=1)
    assert summary["runs"][0]["nodes"][0]["rollback"] == "unchanged"

    state_comparisons = {_ADMISSION_STATE_ASSERTION, _REQUEST_STATE_ASSERTION}
    checked = 0
    for nodeid in dict.fromkeys([*MATRIX_NODES, *CONTROL_NODES, *ROOT_REGRESSION_NODES]):
        comparisons = _source_comparisons((ROOT / nodeid.split("::")[0]).read_text(encoding="utf-8"), nodeid)
        if comparisons is not None:  # some nodes exist only on the candidate commit
            checked += 1
            expected = {PERSISTED_STATE_ASSERTIONS[nodeid]} if nodeid in PERSISTED_STATE_ASSERTIONS else set()
            assert comparisons & state_comparisons == expected, nodeid
    assert checked >= len(MATRIX_NODES)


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


def test_matrix_summary_detects_missing_group_in_full_run(tmp_path):
    _populate_full_synthetic_matrix(tmp_path)
    for name in ("root-regressions-exit.json", "root-regressions.jsonl"):
        (tmp_path / name).unlink()
    rc, summary = _summarize_cli(tmp_path)
    assert rc == 1 and summary["run_scope"] == "full"
    assert summary["missing_labels"] == ["root-regressions"]
    assert summary["sampling_completeness"]["missing_labels"] == ["root-regressions"]
    assert summary["sampling_completeness"]["full_matrix_complete"] is False
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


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
        extra_jsonl_field={"db_leak": "oday_native_parser_abc"},
    )
    assert run_matrix_cli(["--summarize-only", "--output-dir", str(tmp_path)]) == 1
    summary = json.loads((tmp_path / "deidentified-summary.json").read_text(encoding="utf-8"))
    assert summary["audit"]["forbidden_hits"] == [
        {"file": "baseline-4ms.jsonl", "token": "oday_native_parser_"},
        {"file": "baseline-4ms.jsonl", "token": "schema:test.<unexpected>"},
    ]
    assert "receipt_schema:test.<unexpected>" in summary["runs"][0]["sampling"]["reasons"]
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

    def fake_quiet(*args, **kwargs):
        raise TimeoutError("Host CPU pressure avg10 stayed >= 40%")

    def fake_run(*args, **kwargs):
        executed.append(args)
        raise AssertionError("subprocess.run must not be called after quiet gate timeout")

    current_module = sys.modules[__name__]
    sources = {variant: SimpleNamespace(sha=sha, tree=SYNTHETIC_TREES[f"tree_{variant}"], root=tmp_path / variant,
        differences=list) for variant, sha in (
            ("submission", "deadbeef"), ("baseline", BASELINE_SHA), ("candidate", CANDIDATE_SHA))}
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(current_module, "prepare_matrix_archives", lambda repo, archive_root: {
        "head": "deadbeef", "sources": sources, "probe_sha256": "a" * 64, "tooling_test_sha256": "b" * 64,
        "rollback_harness_sha256": "c" * 64})
    monkeypatch.setattr(current_module, "_postgresql_preflight", lambda *_: {"server_version_num": 160009})
    monkeypatch.setattr(current_module, "_verify_import_origins", lambda *_: None)
    monkeypatch.setattr(current_module, "wait_for_quiet_cpu", fake_quiet)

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
    assert summary["host_pressure_abort"] == abort_receipt
    assert summary["audit"]["forbidden_hits"] == []
    assert summary["sampling_completeness"]["selected_scope_complete"] is False


if __name__ == "__main__":
    raise SystemExit(run_matrix_cli())
