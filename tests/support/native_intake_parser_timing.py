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
fully contained samples saw an active backend on the same confirmed cluster and
database with no Lock and no overlapping execute (observed or unobserved) on
that PID; it never proves zero lock time. Non-active states (including
idle/ClientRead), ambiguous or overlapping executes on the same PID (including
unobserved Cursor.execute calls outside an observed operation), unconfirmed
PIDs, cross-source or unconfirmed sources, missing, failed, partial-visibility
and out-of-interval samples remain unknown.
execute_start_ms is the last thing read before the original Cursor.execute, after
the pending SQL was published and the lock released; time before it belongs to
observer_ms, and a sample taken while the start was still unset stays unknown.
If the sampler misses its stop deadline, sampler.stopped is false and EVERY wait
in that test is unknown; SQL, stage and root-budget timing do not depend on the
sampler and are kept. execute_end_ms is recorded immediately when the original
Cursor.execute returns or raises; error classification time is attributed to
observer_ms so post-return samples cannot be absorbed. Operation and stage
boundaries derive start_ms/end_ms and root_remaining_start_ms/end_ms from the
same monotonic clock read, so classification or lock waits after the boundary
cannot skew remaining budget against end_ms. Stage SQL aggregation follows each
query's stage ID and ancestor chain (not wall-clock overlap), so parallel
siblings never cross-count while parent stages remain inclusive. injected_ms is
nonzero only for a delay really performed; any other gap before execute, such as
host preemption, belongs to observer_ms. Each budget keeps both
deadlines: sql_deadline_shortened_ms is negative if the SQL deadline was extended,
and initial_sql_deadline_past_root_ms is positive if it began beyond the root. SQL still running or interrupted at the
receipt has null times and counts as incomplete_sql_count. Query and
sampler overhead are reported; this probe perturbs timing and is not an SLO gate.
Use sampler=off at 0ms and an unloaded run to bound that perturbation.

The first record holds the caller's --parser-timing-run-id (null when not given), so
a launcher can tie its own exit receipt to this file. Each test record lists the
observed connections with the PostgreSQL version the server reported on that
connection; null means it could not be read, and is never filled in from elsewhere.
The session record contains pytest's actual exit status and phase counts; retain
JUnit and the launching process's exit receipt too (setup errors are not passes).
No variant loader, product fallback, assertion/clock/timeout patch or retry exists.
"""
from __future__ import annotations

import functools
import hashlib
import itertools
import json
import math
import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import pytest


def error_category(error):
    """Do not stringify errors: PostgreSQL messages can contain bound data."""
    try:
        state = getattr(error, "sqlstate", None)
    except Exception:
        state = None
    return {"class": type(error).__name__,
        "sqlstate": state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else None}


def connection_source(connection):
    """Return ((normalized_host, port), dbname) for same-source matching, or None.

    Values stay internal and are never serialized into probe receipts.
    """
    try:
        info = connection.info
        raw_host = getattr(info, "hostaddr", None) or getattr(info, "host", None)
        port = getattr(info, "port", None)
        dbname = getattr(info, "dbname", None)
    except Exception:
        return None
    if not isinstance(raw_host, str) or not raw_host:
        return None
    host = os.path.realpath(raw_host) if raw_host.startswith("/") else raw_host.lower()
    if not isinstance(port, int) or isinstance(port, bool) or port <= 0:
        return None
    if not isinstance(dbname, str) or not dbname:
        return None
    return ((host, port), dbname)


def connection_server_version(connection):
    """What this connection's own server reported when it connected (no extra SQL), or None."""
    try:
        version = connection.info.server_version
    except Exception:
        return None  # closed or unreadable: unknown, never assumed
    return version if isinstance(version, int) and not isinstance(version, bool) and version > 0 else None


def sql_deadline_past_root(budget):
    """Lower bound (ms) by which the SQL deadline outlives the monotonic root, or None.

    Isolated PG16 shares this host's clock. Reading monotonic time first means a
    preempted observer can only understate, never invent, an extension.
    """
    deadline = getattr(budget, "deadline", None)
    if not isinstance(deadline, datetime) or deadline.tzinfo is None:
        return None
    root_remaining = budget._monotonic_deadline - time.monotonic()
    return ((deadline - datetime.now(UTC)).total_seconds() - root_remaining) * 1000


def wait_observation(query, trusted=True, peer_intervals=()):
    # A sampler query is not instantaneous. Only associate its entire envelope
    # with the SAME confirmed backend's UNIQUE execute interval, never an
    # adjacent sleep/SQL or an overlapping execute on the same PID.
    q_start = query["execute_start_ms"]
    q_end = query["execute_end_ms"]
    samples = [s for s in query.pop("_samples") if q_start is not None and q_end is not None
        and q_start <= s["start_ms"] <= s["end_ms"] <= q_end]

    def is_unique(sample):
        s_start, s_end = sample["start_ms"], sample["end_ms"]
        return not any(o_start <= s_end and s_start <= o_end for o_start, o_end in peer_intervals)

    known = [s for s in samples if trusted and s["category"] != "unknown" and is_unique(s)]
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
        self._operation_ids = itertools.count(1)
        self._pending_ids = itertools.count(1)
        self.operations = []
        self.budget_observations = {}
        self.connections = {}
        self.pending = {}
        self.unobserved_intervals = []  # internal overlap tracking; never serialized
        self._driver_execute = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sealed = False  # guarded by lock; no sampler write is accepted after close
        self.thread = None
        self.patch = pytest.MonkeyPatch()
        self.monitor = {"mode": sampler, "attempts": 0, "query_ms": 0.0,
            "errors": [], "stopped": True}

    def _ms(self, monotonic_value):
        return (monotonic_value - self.origin) * 1000

    def now(self):
        return self._ms(time.monotonic())

    def remaining(self, operation, at_monotonic=None):
        budgets = operation["_budgets"]
        if not budgets:
            return None
        current = time.monotonic() if at_monotonic is None else at_monotonic
        return (budgets[0]._monotonic_deadline - current) * 1000

    @contextmanager
    def observe(self, kind):
        parent = self.operation.get()
        started_at = time.monotonic()
        started = self._ms(started_at)
        with self.lock:
            operation = {"id": next(self._operation_ids), "kind": kind, "phase": self.phase,
                "parent": parent["id"] if parent else None, "start_ms": started, "end_ms": None,
                "queries": [], "stages": [], "_budgets": [], "error": None,
                "parser_enqueue_attempted": False, "parser_enqueue_completed": False}
            self.operations.append(operation)
        token = self.operation.set(operation)
        stage_token = self.stages.set(())
        ended_at = None
        caught = None
        try:
            yield operation
            ended_at = time.monotonic()
        except BaseException as error:
            ended_at = time.monotonic()
            caught = error
            raise
        finally:
            if ended_at is None:
                ended_at = time.monotonic()
            end_ms = self._ms(ended_at)
            error_info = error_category(caught) if caught is not None else None
            with self.lock:
                remaining_end = self.remaining(operation, at_monotonic=ended_at)
                budgets = [{"class": type(b).__name__,
                    **self.budget_observations[b],
                    "monotonic_deadline_ms": (b._monotonic_deadline - self.origin) * 1000,
                    "sql_deadline_shortened_ms": (
                        self.budget_observations[b]["_initial_sql_deadline"] - b.deadline
                    ).total_seconds() * 1000 if hasattr(b, "deadline") else None}
                    for b in operation.pop("_budgets")]
                for budget in budgets:
                    budget.pop("_initial_sql_deadline")
                operation["error"] = error_info
                operation["end_ms"] = end_ms
                operation["root_remaining_end_ms"] = remaining_end
                operation["budgets"] = budgets
            self.operation.reset(token)
            self.stages.reset(stage_token)

    def _execute_unobserved(self, perform, cursor, statement, *args, **kwargs):
        try:
            connection = getattr(cursor, "connection", None)
            raw_backend = connection.info.backend_pid if connection is not None else None
        except Exception:
            connection = None
            raw_backend = None
        backend = (raw_backend if isinstance(raw_backend, int)
            and not isinstance(raw_backend, bool) and raw_backend > 0 else None)
        source = connection_source(connection) if backend is not None else None
        with self.lock:
            pending_key = next(self._pending_ids)
            interval = {"id": pending_key, "source": source, "pid": backend,
                "start_ms": self.now(), "end_ms": None}
            self.pending[pending_key] = (source, backend, None)
            if not self.sealed:
                self.unobserved_intervals.append(interval)
        execute_end = None
        try:
            result = perform(cursor, statement, *args, **kwargs)
            execute_end = self.now()
            return result
        except BaseException:
            execute_end = self.now()
            raise
        finally:
            if execute_end is None:
                execute_end = self.now()
            with self.lock:
                interval["end_ms"] = execute_end
                self.pending.pop(pending_key, None)

    def execute(self, perform, cursor, statement, *args, **kwargs):
        operation = self.operation.get()
        if operation is None:
            return self._execute_unobserved(perform, cursor, statement, *args, **kwargs)
        started = self.now()
        connection = cursor.connection
        text = statement if isinstance(statement, str) else ""
        stage_id = self.stages.get()[-1] if self.stages.get() else None
        with self.lock:
            # Retain the object until finalization so object IDs cannot be reused.
            seen = self.connections.get(connection)
            if seen is None:
                seen = self.connections[connection] = {"connection": len(self.connections) + 1,
                    "server_version_num": connection_server_version(connection)}
            alias = seen["connection"]
            query_id = len(operation["queries"]) + 1
            pending_key = next(self._pending_ids)
            query = {"id": query_id, "connection": alias, "stage": stage_id,
                "category": "deadline" if "WITH observed AS MATERIALIZED" in text else "other",
                "start_ms": started, "injection_start_ms": None, "injection_end_ms": None,
                "injected_ms": 0.0, "execute_start_ms": None, "execute_end_ms": None,
                "execute_ms": None, "observer_ms": None, "end_ms": None, "error": None,
                "_samples": [], "_source": None, "_backend_pid": None}
            operation["queries"].append(query)
        if self.delay_ms and operation["phase"] == "call":
            query["injection_start_ms"] = self.now()
            time.sleep(self.delay_ms / 1000)
            query["injection_end_ms"] = self.now()
            query["injected_ms"] = query["injection_end_ms"] - query["injection_start_ms"]
        try:
            raw_backend = connection.info.backend_pid
        except Exception:
            raw_backend = None  # closed: only the product's own execute may raise
        backend = (raw_backend if isinstance(raw_backend, int)
            and not isinstance(raw_backend, bool) and raw_backend > 0 else None)
        source = connection_source(connection) if backend is not None else None
        with self.lock:
            query["_backend_pid"] = backend
            query["_source"] = source
            self.pending[pending_key] = (source, backend, query)
        execute_end = None
        caught = None
        try:
            # Everything above is observer time. Nothing may come between these two lines.
            query["execute_start_ms"] = self.now()
            result = perform(cursor, statement, *args, **kwargs)
            execute_end = self.now()
            return result
        except BaseException as error:
            execute_end = self.now()
            caught = error
            raise
        finally:
            if execute_end is None:
                execute_end = self.now()
            called = query["execute_start_ms"] is not None
            with self.lock:
                if called:
                    query["execute_end_ms"] = execute_end
                self.pending.pop(pending_key, None)
            if caught is not None:
                query["error"] = error_category(caught)
            if called:  # interrupted before the original call: incomplete, not a zero-length execute
                query["execute_ms"] = execute_end - query["execute_start_ms"]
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
            observed_pending = [(source, pid, q) for source, pid, q in pending if q is not None]
            if not observed_pending or self.sealed:
                return
            # Published but not yet called: this sample cannot describe that SQL.
            not_called = {id(q) for _, _, q in observed_pending if q["execute_start_ms"] is None}
            self.monitor["attempts"] += 1
        start = self.now()
        categories, failure = {}, None
        sampler_source = None if self.sampler == "fail" else connection_source(connection)
        sampler_cluster = sampler_source[0] if sampler_source is not None else None
        has_unconfirmed_pid = any(pid is None for _, pid, _ in pending)
        potential_pid_counts = Counter(
            pid for source, pid, _ in pending
            if pid is not None and sampler_cluster is not None
            and (source is None or source[0] == sampler_cluster)
        )
        target_pids = [] if has_unconfirmed_pid else sorted({
            pid for source, pid, _ in observed_pending
            if pid is not None and sampler_cluster is not None
            and source is not None and source[0] == sampler_cluster
            and potential_pid_counts[pid] == 1
        })
        try:
            if self.sampler == "fail":
                raise RuntimeError("synthetic sampling failure")
            if target_pids:
                statement = (
                    "SELECT pid,datname,state,wait_event_type FROM pg_stat_activity "
                    "WHERE pid=ANY(%s)"
                )
                if self._driver_execute is not None:
                    with connection.cursor() as cursor:
                        rows = self._driver_execute(cursor, statement, (target_pids,)).fetchall()
                else:
                    rows = connection.execute(statement, (target_pids,)).fetchall()
                row_counts = Counter(pid for pid, *_ in rows)
                allowed = {"Lock", "LWLock", "IO", "Client", "IPC", "Timeout", "Activity", "Extension", "BufferPin"}
                for pid, datname, state, event in rows:
                    if row_counts[pid] != 1:
                        continue
                    if state == "active":
                        category = (event if event in allowed else
                            "no_wait_observed" if event is None else "unknown")
                    else:
                        category = "unknown"
                    categories[pid] = (datname, category)
        except Exception as error:
            failure = error_category(error)
        end = self.now()
        with self.lock:
            if self.sealed:
                return
            if failure:
                self.record_sampler_error(failure)
            self.monitor["query_ms"] += end - start
            for source, pid, query in observed_pending:
                category = "unknown"
                if (failure is None and id(query) not in not_called and not has_unconfirmed_pid and sampler_cluster is not None
                        and source is not None and source[0] == sampler_cluster
                        and potential_pid_counts[pid] == 1 and pid in categories
                        and categories[pid][0] == source[1]):
                    category = categories[pid][1]
                query["_samples"].append({"start_ms": start, "end_ms": end,
                    "category": category})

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
        try:
            self.thread.start()
        except Exception as error:
            # Sampling is optional evidence, not a prerequisite for the test's CALL.
            # Keep an unstarted Thread for diagnosis, but never join it in close().
            with self.lock:
                self.record_sampler_error(error_category(error))
                self.monitor["stopped"] = not self.thread.is_alive()

    def wrap_stage(self, cls, name):
        perform = getattr(cls, name)
        label = cls.__name__ + "." + name

        @functools.wraps(perform)
        def timed(*args, **kwargs):
            operation = self.operation.get()
            if operation is None:
                return perform(*args, **kwargs)
            parents = self.stages.get()
            started_at = time.monotonic()
            started = self._ms(started_at)
            with self.lock:
                stage = {"id": len(operation["stages"]) + 1, "name": label,
                    "parent": parents[-1] if parents else None, "start_ms": started, "end_ms": None,
                    "root_remaining_start_ms": self.remaining(operation, at_monotonic=started_at), "error": None}
                operation["stages"].append(stage)
            token = self.stages.set((*parents, stage["id"]))
            ended_at = None
            caught = None
            try:
                result = perform(*args, **kwargs)
                ended_at = time.monotonic()
                return result
            except BaseException as error:
                ended_at = time.monotonic()
                caught = error
                raise
            finally:
                if ended_at is None:
                    ended_at = time.monotonic()
                end_ms = self._ms(ended_at)
                error_info = error_category(caught) if caught is not None else None
                with self.lock:
                    stage["error"] = error_info
                    stage["end_ms"] = end_ms
                    stage["root_remaining_end_ms"] = self.remaining(operation, at_monotonic=ended_at)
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
        self._driver_execute = execute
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
                    init_end = self.now()
                    past_root = sql_deadline_past_root(budget)
                    with self.lock:
                        operation["_budgets"].append(budget)
                        self.budget_observations[budget] = {"init_start_ms": start,
                            "init_end_ms": init_end,
                            "initial_monotonic_deadline_ms": (budget._monotonic_deadline - self.origin) * 1000,
                            "initial_sql_deadline_past_root_ms": past_root,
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
            if self.thread is not None and self.thread.ident is not None:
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
            unobserved = [dict(item) for item in self.unobserved_intervals]
            connections = [dict(item) for item in self.connections.values()]
            operations = [{**operation, "stages": [dict(s) for s in operation["stages"]],
                "queries": [{**q, "_samples": list(q["_samples"])} for q in operation["queries"]]}
                for operation in self.operations]
        indexed = []
        for operation in operations:
            for query in operation["queries"]:
                if query["execute_start_ms"] is not None:
                    cluster = query["_source"][0] if query["_source"] is not None else None
                    end = math.inf if query["execute_end_ms"] is None else query["execute_end_ms"]
                    indexed.append((id(query), cluster, query["_backend_pid"], query["execute_start_ms"], end))
        for item in unobserved:
            cluster = item["source"][0] if item["source"] is not None else None
            end = math.inf if item["end_ms"] is None else item["end_ms"]
            indexed.append((("unobserved", item["id"]), cluster, item["pid"], item["start_ms"], end))
        for operation in operations:
            operation.pop("_budgets", None)  # present only while the operation is unfinished
            for query in operation["queries"]:
                q_id = id(query)
                q_source = query.pop("_source", None)
                q_pid = query.pop("_backend_pid", None)
                q_cluster = q_source[0] if q_source is not None else None
                if q_pid is None:
                    peers = ()
                else:
                    peers = tuple(
                        (o_start, o_end) for o_id, o_cluster, o_pid, o_start, o_end in indexed
                        if o_id != q_id and (
                            o_pid is None
                            or (o_pid == q_pid and (o_cluster == q_cluster or o_cluster is None or q_cluster is None))
                        )
                    )
                query["wait"] = wait_observation(query, trusted=sampler["stopped"], peer_intervals=peers)
            parent_by_stage = {s["id"]: s["parent"] for s in operation["stages"]}

            def ancestors(stage_id, parents=parent_by_stage):
                chain = set()
                current = stage_id
                while current is not None and current not in chain:
                    chain.add(current)
                    current = parents.get(current)
                return chain

            query_ancestors = {id(q): ancestors(q["stage"]) for q in operation["queries"]}
            for target, is_root in [(operation, True), *[(s, False) for s in operation["stages"]]]:
                started = (list(operation["queries"]) if is_root
                    else [q for q in operation["queries"] if target["id"] in query_ancestors[id(q)]])
                queries = [q for q in started if q["end_ms"] is not None]
                target["sql_count"] = len(queries)
                target["incomplete_sql_count"] = len(started) - len(queries)
                target["deadline_sql_count"] = sum(q["category"] == "deadline" for q in queries)
                for field in ("injected_ms", "execute_ms", "observer_ms"):
                    target[field] = sum(q[field] for q in queries)
        return {"connections": connections, "operations": operations, "sampler": sampler}


def pytest_addoption(parser):
    group = parser.getgroup("parser timing (explicit engineering probe)")
    group.addoption("--parser-timing-output", help="New JSONL receipt file (never overwritten)")
    group.addoption("--parser-timing-run-id", help="One-time 32-digit hex ID of this launch, copied into the receipt")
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
    run_id = config.getoption("parser_timing_run_id")
    if run_id is not None and not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise pytest.UsageError("Parser timing run ID must be 32 lowercase hex digits")
    plugin = TimingPlugin(Path(output), delay, sample, config.getoption("parser_timing_sampler"), run_id)
    config.pluginmanager.register(plugin, "parser-timing-receipts")
    config.add_cleanup(plugin.close)


class TimingPlugin:
    def __init__(self, output, delay, sample, sampler, run_id=None):
        self.stream = output.open("x", encoding="utf-8")
        self.settings = {"delay_ms": delay, "sample_ms": sample, "sampler": sampler}
        self.probe = None
        self.counts = Counter()
        self.emit({"type": "run", "run_id": run_id})  # first, so an interrupted run is still identified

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
        if self.probe is not None:
            self.probe.phase = "setup"

    def pytest_runtest_call(self):
        if self.probe is not None:
            self.probe.phase = "call"

    def pytest_runtest_teardown(self):
        if self.probe is not None:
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
