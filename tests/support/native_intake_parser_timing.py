"""Opt-in engineering probe; never imported by conftest or a product entry point.

Example (isolated PG16 only; DSN is read, never written)::

    uv run pytest -p tests.support.native_intake_parser_timing \
      --parser-timing-output=/scratch/run.jsonl --parser-timing-delay-ms=2 NODE...

Use identical nodes, database provisioning, source versions and settings for
both revisions. Delay applies only to SQL inside observed parser/HTTP operations
in pytest's CALL phase, as in the original matched_probe. Setup is observed but
not delayed. No SQL/parameters, response bodies, exception messages, database
names, credentials, raw PIDs or resource identifiers leave this probe. Node IDs
are SHA256 references (map them using the separately retained command).

Times use ONE monotonic origin, in milliseconds. Injection and actual execute
intervals are separate. Stage totals are inclusive and must not be summed across
nested stages. A parser_admit inside an http operation is a separate child
operation: its SQL is not repeated in the parent's totals. Only Cursor.execute is
wrapped, so BEGIN/COMMIT/ROLLBACK appear solely as unattributed operation time.
execute_ms includes driver/network/server time, NOT just server CPU.
Wait sampling is not a duration estimate: sampled_no_lock means only that some
fully contained samples saw no Lock; it never proves zero lock time. Missing,
failed, partial-visibility and out-of-interval samples remain unknown. If the
sampler misses its stop deadline, sampler.stopped is false and EVERY wait in that
test is unknown; SQL, stage and root-budget timing do not depend on the sampler and
are kept. injected_ms is nonzero only for a delay really performed; any other gap
before execute, such as host preemption, belongs to observer_ms. SQL still running
or interrupted at the receipt has null times and counts as incomplete_sql_count.
Query and
sampler overhead are reported; this probe perturbs timing and is not an SLO gate.
Use sampler=off at 0ms and an unloaded run to bound that perturbation.

The session record contains pytest's actual exit status and phase counts; retain
JUnit and the launching process's exit receipt too (setup errors are not passes).
No variant loader, product fallback, assertion/clock/timeout patch or retry exists.
"""
from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import pytest


def error_category(error):
    """Do not stringify errors: PostgreSQL messages can contain bound data."""
    state = getattr(error, "sqlstate", None)
    return {"class": type(error).__name__,
        "sqlstate": state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else None}


def wait_observation(query, trusted=True):
    # A sampler query is not instantaneous. Only associate its entire envelope
    # with the SAME backend's SAME execute interval, never an adjacent sleep/SQL.
    samples = [s for s in query.pop("_samples") if query["execute_end_ms"] is not None
        and query["execute_start_ms"] <= s["start_ms"] <= s["end_ms"] <= query["execute_end_ms"]]
    known = [s for s in samples if trusted and s["category"] != "unknown"]
    counts = Counter(s["category"] for s in known)
    status = ("sampled_lock" if counts["Lock"] else
        "sampled_no_lock" if known and len(known) == len(samples) else "unknown")
    return {"status": status, "samples": len(samples), "known_samples": len(known),
        "categories": dict(counts), "unknown_samples": len(samples) - len(known),
        "lock_wait_ms": None}  # sparse snapshots cannot measure a wait duration


class TimingProbe:
    """Session-owned patch lifetime; ContextVars isolate concurrent operations."""

    stop_timeout = 4  # seconds; a late sampler loses its observation, not the test

    def __init__(self, delay_ms=0, sample_ms=10, sampler="live"):
        self.delay_ms, self.sample_ms, self.sampler = delay_ms, sample_ms, sampler
        self.origin = time.monotonic()
        self.operation = ContextVar("parser_timing_operation", default=None)
        self.stages = ContextVar("parser_timing_stages", default=())
        self.phase = "setup"
        self.operations = []
        self.budget_observations = {}
        self.connections = {}
        self.pending = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sealed = False  # guarded by lock; no sampler write is accepted after close
        self.thread = None
        self.patch = pytest.MonkeyPatch()
        self.monitor = {"mode": sampler, "attempts": 0, "query_ms": 0.0,
            "errors": [], "stopped": True}

    def now(self):
        return (time.monotonic() - self.origin) * 1000

    def remaining(self, operation):
        budgets = operation["_budgets"]
        return (budgets[0]._monotonic_deadline - time.monotonic()) * 1000 if budgets else None

    @contextmanager
    def observe(self, kind):
        parent = self.operation.get()
        operation = {"id": len(self.operations) + 1, "kind": kind, "phase": self.phase,
            "parent": parent["id"] if parent else None, "start_ms": self.now(), "end_ms": None,
            "queries": [], "stages": [], "_budgets": [], "error": None,
            "parser_enqueue_attempted": False, "parser_enqueue_completed": False}
        self.operations.append(operation)
        token = self.operation.set(operation)
        stage_token = self.stages.set(())
        try:
            yield operation
        except BaseException as error:
            operation["error"] = error_category(error)
            raise
        finally:
            operation["end_ms"] = self.now()
            operation["root_remaining_end_ms"] = self.remaining(operation)
            operation["budgets"] = [{"class": type(b).__name__,
                **self.budget_observations[b],
                "monotonic_deadline_ms": (b._monotonic_deadline - self.origin) * 1000,
                "sql_deadline_shortened_ms": (
                    self.budget_observations[b]["_initial_sql_deadline"] - b.deadline
                ).total_seconds() * 1000 if hasattr(b, "deadline") else None}
                for b in operation.pop("_budgets")]
            for budget in operation["budgets"]:
                budget.pop("_initial_sql_deadline")
            self.operation.reset(token)
            self.stages.reset(stage_token)

    def execute(self, perform, cursor, statement, *args, **kwargs):
        operation = self.operation.get()
        if operation is None:
            return perform(cursor, statement, *args, **kwargs)
        started = self.now()
        connection = cursor.connection
        with self.lock:
            # Retain the object until finalization so object IDs cannot be reused.
            alias = self.connections.setdefault(connection, len(self.connections) + 1)
        text = statement if isinstance(statement, str) else ""
        query = {"id": len(operation["queries"]) + 1, "connection": alias,
            "stage": self.stages.get()[-1] if self.stages.get() else None,
            "category": "deadline" if "WITH observed AS MATERIALIZED" in text else "other",
            "start_ms": started, "injection_start_ms": None, "injection_end_ms": None,
            "injected_ms": 0.0, "execute_start_ms": None, "execute_end_ms": None,
            "execute_ms": None, "observer_ms": None, "end_ms": None, "error": None, "_samples": []}
        operation["queries"].append(query)
        key = (operation["id"], query["id"])
        if self.delay_ms and operation["phase"] == "call":
            query["injection_start_ms"] = self.now()
            time.sleep(self.delay_ms / 1000)
            query["injection_end_ms"] = self.now()
            query["injected_ms"] = query["injection_end_ms"] - query["injection_start_ms"]
        try:
            backend = connection.info.backend_pid
        except Exception:
            backend = None  # closed: only the product's own execute may raise
        # Publish only the actual execute interval, after the injected delay.
        if backend is not None:
            with self.lock:
                self.pending[key] = (backend, query)
        query["execute_start_ms"] = self.now()
        try:
            return perform(cursor, statement, *args, **kwargs)
        except BaseException as error:
            query["error"] = error_category(error)
            raise
        finally:
            query["execute_end_ms"] = self.now()
            with self.lock:
                self.pending.pop(key, None)
            query["execute_ms"] = query["execute_end_ms"] - query["execute_start_ms"]
            ended = self.now()
            query["observer_ms"] = max(0, ended - started - query["injected_ms"] - query["execute_ms"])
            query["end_ms"] = ended  # last: marks a complete query for receipt()

    def record_sampler_error(self, category):
        """Caller holds lock."""
        if not self.sealed and category not in self.monitor["errors"]:
            self.monitor["errors"].append(category)

    def sample(self, connection):
        with self.lock:
            pending = list(self.pending.values())
            if not pending or self.sealed:
                return
            self.monitor["attempts"] += 1
        start = self.now()
        categories, failure = {}, None
        try:
            if self.sampler == "fail":
                raise RuntimeError("synthetic sampling failure")
            rows = connection.execute("SELECT pid,state,wait_event_type FROM pg_stat_activity "
                "WHERE pid=ANY(%s)", (list({pid for pid, _ in pending}),)).fetchall()
            allowed = {"Lock", "LWLock", "IO", "Client", "IPC", "Timeout", "Activity", "Extension", "BufferPin"}
            for pid, state, event in rows:
                categories[pid] = (event if event in allowed else
                    "no_wait_observed" if state == "active" and event is None else "unknown")
        except Exception as error:
            failure = error_category(error)
        end = self.now()
        with self.lock:
            if self.sealed:
                return
            if failure:
                self.record_sampler_error(failure)
            self.monitor["query_ms"] += end - start
            for pid, query in pending:
                query["_samples"].append({"start_ms": start, "end_ms": end,
                    "category": categories.get(pid, "unknown")})

    def start_sampler(self):
        if self.sampler == "off":
            return

        def run():
            try:
                if self.sampler == "fail":
                    while not self.stop.wait(self.sample_ms / 1000):
                        self.sample(None)
                    return
                import psycopg
                dsn = os.environ.get("INTAKE_TEST_DATABASE_URL")
                if not dsn:
                    with self.lock:
                        self.record_sampler_error({"class": "MissingSamplerDSN", "sqlstate": None})
                    return
                with psycopg.connect(dsn, autocommit=True, connect_timeout=2,
                        options="-c statement_timeout=1000", application_name="parser-timing-sampler") as connection:
                    while not self.stop.wait(self.sample_ms / 1000):
                        self.sample(connection)
            except Exception as error:
                with self.lock:
                    self.record_sampler_error(error_category(error))

        self.thread = threading.Thread(target=run, name="parser-timing-sampler", daemon=True)
        self.monitor["stopped"] = False
        self.thread.start()

    def wrap_stage(self, cls, name):
        perform = getattr(cls, name)
        label = cls.__name__ + "." + name

        @functools.wraps(perform)
        def timed(*args, **kwargs):
            operation = self.operation.get()
            if operation is None:
                return perform(*args, **kwargs)
            parents = self.stages.get()
            stage = {"id": len(operation["stages"]) + 1, "name": label,
                "parent": parents[-1] if parents else None, "start_ms": self.now(), "end_ms": None,
                "root_remaining_start_ms": self.remaining(operation), "error": None}
            operation["stages"].append(stage)
            token = self.stages.set((*parents, stage["id"]))
            try:
                return perform(*args, **kwargs)
            except BaseException as error:
                stage["error"] = error_category(error)
                raise
            finally:
                stage["end_ms"] = self.now()
                stage["root_remaining_end_ms"] = self.remaining(operation)
                self.stages.reset(token)
        self.patch.setattr(cls, name, timed)

    def install(self):
        from psycopg import Cursor
        from starlette.testclient import TestClient

        from modules.listing.application.native_intake_assisted_entry_history import (
            NativeAssistedEntryHistory,
        )
        from modules.listing.application.native_intake_parser import NativeIntakeParserOwner
        from modules.listing.application.native_intake_parser_input import (
            NativeParserManualInputReader,
        )
        from modules.listing.application.native_intake_parser_prerequisites import (
            NativeParserAdmissionPrerequisites,
        )
        from modules.listing.application.native_intake_pending_commands import (
            NativeIntakeCommandBudget,
            NativeIntakePendingCommands,
        )
        from shared.infrastructure.persistence.job_queue import DurableJobQueue

        execute = Cursor.execute
        self.patch.setattr(Cursor, "execute", lambda cursor, statement, *a, **kw:
            self.execute(execute, cursor, statement, *a, **kw))
        init = NativeIntakeCommandBudget.__init__

        def budget_init(budget, *args, **kwargs):
            start = self.now()
            try:
                return init(budget, *args, **kwargs)
            finally:
                operation = self.operation.get()
                if operation is not None and hasattr(budget, "_monotonic_deadline"):
                    operation["_budgets"].append(budget)
                    self.budget_observations[budget] = {"init_start_ms": start,
                        "init_end_ms": self.now(),
                        "initial_monotonic_deadline_ms": (budget._monotonic_deadline - self.origin) * 1000,
                        "_initial_sql_deadline": getattr(budget, "deadline", None)}
        self.patch.setattr(NativeIntakeCommandBudget, "__init__", budget_init)

        for cls, name in ((NativeParserAdmissionPrerequisites, "verify"),
                (NativeParserManualInputReader, "read"),
                (NativeParserManualInputReader, "current_authority"),
                (NativeIntakePendingCommands, "require_clear"),
                (NativeIntakePendingCommands, "terminal_closure"),
                (NativeAssistedEntryHistory, "committed_result_with_command"),
                (NativeIntakeParserOwner, "_confirm")):
            self.wrap_stage(cls, name)

        def wrap_operation(cls, name, kind):
            perform = getattr(cls, name)

            @functools.wraps(perform)
            def invoke(*args, **kwargs):
                with self.observe(kind) as operation:
                    result = perform(*args, **kwargs)
                    if kind == "http":
                        operation["http_status"] = result.status_code
                    return result
            self.patch.setattr(cls, name, invoke)
        wrap_operation(NativeIntakeParserOwner, "admit", "parser_admit")
        wrap_operation(TestClient, "request", "http")
        enqueue = DurableJobQueue.enqueue

        def enqueued(owner, request, *args, **kwargs):
            operation = self.operation.get()
            observed = operation is not None and request.job_type == "native-intake-parser"
            if observed:
                operation["parser_enqueue_attempted"] = True
            result = enqueue(owner, request, *args, **kwargs)
            if observed:
                operation["parser_enqueue_completed"] = True
            return result
        self.patch.setattr(DurableJobQueue, "enqueue", enqueued)
        self.start_sampler()

    def close(self):
        self.stop.set()
        try:
            if self.thread:
                self.thread.join(timeout=self.stop_timeout)
        finally:
            self.patch.undo()
            with self.lock:
                if not self.sealed:
                    self.monitor["stopped"] = self.thread is None or not self.thread.is_alive()
                    if not self.monitor["stopped"]:
                        self.record_sampler_error({"class": "SamplerStopTimeout", "sqlstate": None})
                    self.sealed = True

    def receipt(self):
        # Copy under the sampler's lock; a late thread can change neither the copy
        # nor (once sealed) its source. A stuck sampler only makes waits unknown.
        with self.lock:
            sampler = {**self.monitor, "errors": list(self.monitor["errors"])}
            operations = [{**operation, "stages": [dict(s) for s in operation["stages"]],
                "queries": [{**q, "_samples": list(q["_samples"])} for q in operation["queries"]]}
                for operation in self.operations]
        for operation in operations:
            operation.pop("_budgets", None)  # present only while the operation is unfinished
            for query in operation["queries"]:
                query["wait"] = wait_observation(query, trusted=sampler["stopped"])
            for stage in [operation, *operation["stages"]]:
                end = math.inf if stage["end_ms"] is None else stage["end_ms"]
                started = [q for q in operation["queries"] if stage["start_ms"] <= q["start_ms"] <= end]
                queries = [q for q in started if q["end_ms"] is not None and q["end_ms"] <= end]
                stage["sql_count"] = len(queries)
                stage["incomplete_sql_count"] = len(started) - len(queries)
                stage["deadline_sql_count"] = sum(q["category"] == "deadline" for q in queries)
                for field in ("injected_ms", "execute_ms", "observer_ms"):
                    stage[field] = sum(q[field] for q in queries)
        return {"operations": operations, "sampler": sampler}


def pytest_addoption(parser):
    group = parser.getgroup("parser timing (explicit engineering probe)")
    group.addoption("--parser-timing-output", help="New JSONL receipt file (never overwritten)")
    group.addoption("--parser-timing-delay-ms", type=float, default=0)
    group.addoption("--parser-timing-sample-ms", type=float, default=10)
    group.addoption("--parser-timing-sampler", choices=("live", "off", "fail"), default="live")


def pytest_configure(config):
    output = config.getoption("parser_timing_output")
    if not output:
        raise pytest.UsageError("Explicit parser timing plugin requires --parser-timing-output")
    delay, sample = (config.getoption("parser_timing_" + key) for key in ("delay_ms", "sample_ms"))
    if not (math.isfinite(delay) and 0 <= delay <= 100 and math.isfinite(sample) and 1 <= sample <= 1000):
        raise pytest.UsageError("Parser timing requires delay 0..100ms and sampling 1..1000ms")
    if getattr(config.option, "numprocesses", 0) or hasattr(config, "workerinput"):
        raise pytest.UsageError("Parser timing requires serial pytest, not xdist")
    plugin = TimingPlugin(Path(output), delay, sample, config.getoption("parser_timing_sampler"))
    config.pluginmanager.register(plugin, "parser-timing-receipts")
    config.add_cleanup(plugin.close)


class TimingPlugin:
    def __init__(self, output, delay, sample, sampler):
        self.stream = output.open("x", encoding="utf-8")
        self.settings = {"delay_ms": delay, "sample_ms": sample, "sampler": sampler}
        self.probe = None
        self.counts = Counter()

    def emit(self, record):
        self.stream.write(json.dumps(record, allow_nan=False) + "\n")
        self.stream.flush()

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        self.probe = TimingProbe(**self.settings)
        try:
            self.probe.install()
            yield
        finally:
            self.probe.close()
            self.emit({"type": "test", "node_ref": hashlib.sha256(item.nodeid.encode()).hexdigest(),
                "settings": self.settings, **self.probe.receipt()})
            self.probe = None

    def pytest_runtest_setup(self):
        self.probe.phase = "setup"

    def pytest_runtest_call(self):
        self.probe.phase = "call"

    def pytest_runtest_teardown(self):
        self.probe.phase = "teardown"

    def pytest_runtest_logreport(self, report):
        self.counts[report.when + ":" + report.outcome] += 1
        self.emit({"type": "phase", "node_ref": hashlib.sha256(report.nodeid.encode()).hexdigest(),
            "phase": report.when, "outcome": report.outcome, "duration_ms": report.duration * 1000})

    def pytest_sessionfinish(self, session, exitstatus):
        self.emit({"type": "session", "exitstatus": int(exitstatus), "phase_counts": dict(self.counts)})

    def close(self):
        if self.probe:
            self.probe.close()
        self.stream.close()
