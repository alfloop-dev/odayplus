#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from unittest import mock

import common
import runtime_state
import supervisor_watchdog


class SupervisorWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.state_file = self.root / "state.json"
        self.activity_log = self.root / "activity-log.jsonl"
        self.config = {
            "paths": {
                "state_file": str(self.state_file),
                "activity_log": str(self.activity_log),
            },
            "watchdog": {
                "state_file": str(self.root / "watchdog-state.json"),
                "metrics_file": str(self.root / "metrics.jsonl"),
                "heartbeat_stale_seconds": 900,
                "restart_budget_window_seconds": 900,
                "max_restarts_per_window": 2,
                "max_restarts_per_hour": 4,
                "backoff_schedule_seconds": [0, 0, 0],
                "circuit_cooldown_seconds": 1800,
                "safe_mode_seconds": 120,
                "min_disk_free_gb": 2.0,
                "max_disk_used_percent": 95.0,
                "min_memory_available_mb": 512,
                "max_load_1m": 24.0,
                "max_active_workers": 12,
            },
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.activity_log.write_text("", encoding="utf-8")

    def write_state(self, payload: dict) -> None:
        self.state_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def write_pid(self, pid: int) -> None:
        (self.state_file.parent / "supervisor.pid").write_text(f"{pid}\n", encoding="utf-8")

    def ok_resource(self) -> dict:
        return {
            "disk_free_gb": 10.0,
            "disk_used_percent": 50.0,
            "memory_available_mb": 4096,
            "load_1m": 1.0,
            "active_worker_count": 0,
            "state_parent_writable": True,
        }

    def test_healthy_supervisor_observes_only(self) -> None:
        now = datetime.now(UTC)
        self.write_pid(123)
        self.write_state({"supervisor": {"pid": 123, "last_heartbeat_at": supervisor_watchdog.isoformat_utc(now), "lifecycle": "running"}})

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=True),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "observe_only")
        self.assertEqual(result["reason"], "supervisor_healthy")

    def test_resource_pressure_suppresses_restart_and_opens_circuit(self) -> None:
        self.write_pid(123)
        self.write_state({"supervisor": {"pid": 123, "last_heartbeat_at": "2026-05-18T13:00:00Z", "lifecycle": "running"}})
        pressure = self.ok_resource()
        pressure["disk_free_gb"] = 0.5

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=False),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=pressure),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "suppress_restart")
        self.assertIn("resource_pressure", result["reason"])
        watchdog_state = json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))
        self.assertTrue(watchdog_state["circuit"]["open"])

    def test_unhealthy_supervisor_restarts_with_safe_mode(self) -> None:
        self.write_pid(123)
        self.write_state({"supervisor": {"pid": 123, "last_heartbeat_at": "2026-05-18T13:00:00Z", "lifecycle": "running"}})
        log_path = self.root / "restart.log"

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=False),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(supervisor_watchdog, "start_supervisor", return_value=(999, log_path)),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "restart_supervisor")
        self.assertEqual(result["new_pid"], 999)
        runtime_state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn("safe_mode_until", runtime_state["watchdog"])
        self.assertEqual(runtime_state["watchdog"]["safe_mode_reason"], "pid_not_alive")
        watchdog_state = json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))
        self.assertEqual(watchdog_state["restart_attempts"][0]["new_pid"], 999)

    def test_restart_budget_suppresses_after_window_exhausted(self) -> None:
        now = datetime.now(UTC)
        self.write_pid(123)
        self.write_state({"supervisor": {"pid": 123, "last_heartbeat_at": "2026-05-18T13:00:00Z", "lifecycle": "running"}})
        (self.root / "watchdog-state.json").write_text(
            json.dumps(
                {
                    "restart_attempts": [
                        {"at": supervisor_watchdog.isoformat_utc(now - supervisor_watchdog.timedelta(seconds=120)), "reason": "pid_not_alive"},
                        {"at": supervisor_watchdog.isoformat_utc(now - supervisor_watchdog.timedelta(seconds=60)), "reason": "pid_not_alive"},
                    ],
                    "circuit": {"open": False, "reason": None, "opened_at": None, "until": None},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=False),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "suppress_restart")
        self.assertEqual(result["reason"], "restart_budget_window_exhausted")
        watchdog_state = json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))
        self.assertTrue(watchdog_state["circuit"]["open"])

    def hold_lock(self, pid: int = 999):
        """Create supervisor.lock and hold an exclusive flock for the test's lifetime."""
        lock_path = self.state_file.parent / "supervisor.lock"
        lock_path.write_text(f"{pid}\n", encoding="utf-8")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(handle.close)
        return handle

    def test_supervisor_lock_held_true_when_locked(self) -> None:
        self.hold_lock()
        self.assertTrue(supervisor_watchdog.supervisor_lock_held(self.config))

    def test_supervisor_lock_held_false_when_absent_or_free(self) -> None:
        # No lock file at all.
        self.assertFalse(supervisor_watchdog.supervisor_lock_held(self.config))
        # File present but nobody holds the flock.
        (self.state_file.parent / "supervisor.lock").write_text("0\n", encoding="utf-8")
        self.assertFalse(supervisor_watchdog.supervisor_lock_held(self.config))

    def test_lock_held_with_missing_pid_observes_only(self) -> None:
        """Regression: clean-restart seam (pid file gone) while the flock is held
        must NOT trigger a missing_pid restart."""
        now = datetime.now(UTC)
        self.hold_lock()
        # Deliberately do NOT write supervisor.pid -> read_pid_file returns None.
        self.write_state({"supervisor": {"last_heartbeat_at": supervisor_watchdog.isoformat_utc(now), "lifecycle": "running"}})

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=False),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(supervisor_watchdog, "start_supervisor", return_value=(999, self.root / "r.log")),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "observe_only")
        self.assertEqual(result["reason"], "supervisor_healthy")
        self.assertTrue(result["lock_held"])

    def test_no_lock_and_missing_pid_restarts(self) -> None:
        """No flock held AND no pid file -> genuinely dead -> restart with missing_pid."""
        now = datetime.now(UTC)
        # No lock file, no pid file.
        self.write_state({"supervisor": {"last_heartbeat_at": supervisor_watchdog.isoformat_utc(now), "lifecycle": "running"}})

        with (
            mock.patch.object(supervisor_watchdog, "supervisor_pid_is_live", return_value=False),
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(supervisor_watchdog, "start_supervisor", return_value=(999, self.root / "r.log")),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        self.assertEqual(result["decision"], "restart_supervisor")
        self.assertEqual(result["reason"], "missing_pid")
        self.assertFalse(result["lock_held"])

    def select(self, runtime: Path) -> str:
        """Select ``runtime`` anew and return what a rollout tells the start it then asks for."""
        link = self.root / "runtime-current"
        link.unlink(missing_ok=True)
        link.symlink_to(runtime)
        return common.runtime_selection_token(link, common.link_identity(link))

    def test_start_bound_to_a_selection_spends_nothing_once_it_is_not_its_own(self) -> None:
        """No stop, no start, no restart attempt and no safe mode at the cost of whoever took over."""
        self.write_state({"supervisor": {"last_heartbeat_at": "2026-01-01T00:00:00Z"}})
        before = self.state_file.read_bytes()
        mine = self.select(common.ROOT)
        for case, token, lock_held, expected in (
            ("another start is alive", lambda: mine, True, "supervisor_started_elsewhere:stale_heartbeat"),
            ("selected again", lambda: (self.select(common.ROOT), mine)[1], False, "selection_lost:"),
            ("unusable", lambda: "{}", False, "selection_lost:unusable"),
            ("of another checkout", lambda: self.select(self.root), False, "selection_lost:"),
        ):
            with self.subTest(case), \
                 mock.patch.dict(os.environ, {common.RUNTIME_SELECTION_ENV_VAR: token()}), \
                 mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()), \
                 mock.patch.object(supervisor_watchdog, "supervisor_lock_held", return_value=lock_held), \
                 mock.patch.object(supervisor_watchdog, "stop_live_supervisor") as stop, \
                 mock.patch.object(supervisor_watchdog, "start_supervisor") as start:
                result = supervisor_watchdog.run_watchdog(self.config, restart=True)
                self.assertEqual(result["decision"], "suppress_restart")
                self.assertTrue(result["reason"].startswith(expected), result["reason"])
                stop.assert_not_called()
                start.assert_not_called()
                self.assertEqual(result["restart_count_window"], 0)
                self.assertEqual(self.state_file.read_bytes(), before)

    def test_start_bound_to_a_selection_is_left_to_its_rollout_to_charge(self) -> None:
        """The rollout charges it once it is settled, or takes back whatever it left behind."""
        settings = supervisor_watchdog.watchdog_settings(self.config)
        cron = self.attempt(7, 60, datetime.now(UTC))
        supervisor_watchdog.charge_restart(self.config, settings, cron)
        before = (self.root / "watchdog-state.json").read_bytes()
        with mock.patch.dict(os.environ, {common.RUNTIME_SELECTION_ENV_VAR: self.select(common.ROOT)}), \
             mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()), \
             mock.patch.object(supervisor_watchdog, "budget_suppression_reason", return_value=None), \
             mock.patch.object(supervisor_watchdog, "start_supervisor", return_value=(999, self.root / "r.log")):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)
        self.assertEqual((result["decision"], result["attempt"]["new_pid"]), ("restart_supervisor", 999))
        self.assertEqual((self.root / "watchdog-state.json").read_bytes(), before)

        def attempts() -> list[object]:
            return supervisor_watchdog.load_watchdog_state(self.config, settings)["restart_attempts"]

        def safe_mode() -> object:
            return json.loads(self.state_file.read_text())["watchdog"]["safe_mode_until"]

        self.assertIsNotNone(safe_mode())
        supervisor_watchdog.charge_restart(self.config, settings, result["attempt"])
        self.assertEqual(attempts(), [cron, result["attempt"]])
        supervisor_watchdog.refund_restart(self.config, settings, {"new_pid": 998})
        self.assertEqual(attempts(), [cron, result["attempt"]])
        self.assertIsNotNone(safe_mode())
        supervisor_watchdog.refund_restart(self.config, settings, {"new_pid": 999})
        self.assertEqual(attempts(), [cron])
        self.assertIsNone(safe_mode())

    def attempt(self, new_pid: int, age: int, now: datetime) -> dict[str, object]:
        at = supervisor_watchdog.isoformat_utc(now - timedelta(seconds=age))
        return {"at": at, "reason": "pid_not_alive", "new_pid": new_pid, "log_path": f"{new_pid}-{at}.log"}

    def test_refund_withdraws_only_a_circuit_that_has_lost_its_ground(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        lost = self.attempt(999, 60, now)
        until = supervisor_watchdog.isoformat_utc(now + timedelta(seconds=1800))
        window, hour = "restart_budget_window_exhausted", "restart_budget_hour_exhausted"
        # Limits, ages of the other attempts, why the circuit opened, 30 seconds ago, and what holds afterwards.
        for case, limits, others, reason, expected in (
            ("window", (1, 9), (), window, None),
            ("window, others before it", (2, 9), (1000, 120), window, None),
            ("window, others enough", (2, 9), (180, 120), window, "watchdog_circuit_open"),
            ("window, others enough then but not now", (1, 9), (920,), window, "watchdog_circuit_open"),
            ("window, others enough now but not then", (1, 9), (10,), window, window),
            ("hour", (9, 1), (), hour, None),
            ("hour, others enough", (9, 1), (1800,), hour, "watchdog_circuit_open"),
            ("hour, others too old", (9, 1), (4000,), hour, None),
            ("window lost, hour still spent", (1, 2), (1800, 1700), window, "watchdog_circuit_open"),
            ("another ground", (1, 9), (), "resource_pressure:load_above_threshold", "watchdog_circuit_open"),
            ("never opened", (1, 9), (), None, None),
            ("backoff of another start", (9, 9), (20,), None, "restart_backoff_active"),
        ):
            with self.subTest(case):
                self.config["watchdog"].update(
                    max_restarts_per_window=limits[0], max_restarts_per_hour=limits[1], backoff_schedule_seconds=[30],
                )
                settings = supervisor_watchdog.watchdog_settings(self.config)
                kept = [self.attempt(index, age, now) for index, age in enumerate(others, start=1)]
                circuit = {
                    "open": reason is not None, "reason": reason, "until": until,
                    "opened_at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=30)),
                }
                attempts = sorted([*kept, lost], key=lambda entry: str(entry["at"]))
                supervisor_watchdog.save_watchdog_state(
                    self.config, {"restart_attempts": attempts, "circuit": dict(circuit)}, settings,
                )
                supervisor_watchdog.refund_restart(self.config, settings, lost)
                state = supervisor_watchdog.load_watchdog_state(self.config, settings)
                self.assertEqual(state["restart_attempts"], kept)
                if expected == "watchdog_circuit_open":
                    self.assertEqual(state["circuit"], circuit)
                # A second refund finds nothing of its own, whatever was written since.
                before = (self.root / "watchdog-state.json").read_bytes()
                supervisor_watchdog.refund_restart(self.config, settings, lost)
                self.assertEqual((self.root / "watchdog-state.json").read_bytes(), before)
                self.assertEqual(supervisor_watchdog.budget_suppression_reason(state, now, settings), expected)

    def test_refund_takes_neither_a_reused_pid_nor_the_safe_mode_of_another_start(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        settings = supervisor_watchdog.watchdog_settings(self.config)
        earlier, lost, winner = self.attempt(999, 7200, now), self.attempt(999, 0, now), self.attempt(7, 0, now)
        for case, others, safe_mode_kept in (("alone", [earlier], False), ("same second", [earlier, winner], True)):
            # A version that charges the start itself reports only these two.
            for start in (lost, {key: lost[key] for key in ("new_pid", "log_path")}):
                with self.subTest(case, known=sorted(start)):
                    self.write_state({"watchdog": {"safe_mode_started_at": lost["at"], "safe_mode_until": "later"}})
                    supervisor_watchdog.save_watchdog_state(
                        self.config, {"restart_attempts": [*others, lost]}, settings,
                    )
                    supervisor_watchdog.refund_restart(self.config, settings, start)
                    state = supervisor_watchdog.load_watchdog_state(self.config, settings)
                    self.assertEqual(state["restart_attempts"], others)
                    until = json.loads(self.state_file.read_text())["watchdog"]["safe_mode_until"]
                    self.assertEqual(until, "later" if safe_mode_kept else None)

    def test_refund_tells_starts_of_the_same_second_apart(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        settings = supervisor_watchdog.watchdog_settings(self.config)
        name, earlier = supervisor_watchdog.new_start_id(now), now - timedelta(seconds=5)
        self.assertNotEqual(name, supervisor_watchdog.new_start_id(now))
        named = {**self.attempt(999, 0, now), "start_id": name}
        unnamed = self.attempt(999, 0, now)
        for case, lost, safe_mode_id, kept in (
            ("its own", named, name, False),
            ("of another start", named, supervisor_watchdog.new_start_id(now), True),
            ("of an older version", named, None, True),
            ("a named one is not an older version's", unnamed, name, True),
            # An older version leaves the name of the safe mode it replaces.
            ("name left from before", unnamed, supervisor_watchdog.new_start_id(earlier), False),
        ):
            with self.subTest(case):
                self.write_state({"watchdog": {
                    "safe_mode_started_at": lost["at"], "safe_mode_start_id": safe_mode_id, "safe_mode_until": "later",
                }})
                supervisor_watchdog.save_watchdog_state(self.config, {"restart_attempts": [lost]}, settings)
                supervisor_watchdog.refund_restart(self.config, settings, lost)
                until = json.loads(self.state_file.read_text())["watchdog"]["safe_mode_until"]
                self.assertEqual(until, "later" if kept else None)

    def test_recorded_start_is_the_last_one_with_that_pid(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        settings = supervisor_watchdog.watchdog_settings(self.config)
        reused, running = self.attempt(999, 7200, now), self.attempt(999, 5, now)
        supervisor_watchdog.save_watchdog_state(
            self.config, {"restart_attempts": [reused, running, self.attempt(7, 1, now)]}, settings,
        )
        self.assertEqual(supervisor_watchdog.recorded_start(self.config, settings, 999), running)
        self.assertIsNone(supervisor_watchdog.recorded_start(self.config, settings, 998))

    def test_late_charge_does_not_shorten_the_backoff_of_a_later_attempt(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        settings = {**supervisor_watchdog.watchdog_settings(self.config), "backoff_schedule_seconds": [30]}
        later, late = self.attempt(7, 10, now), self.attempt(999, 60, now)
        for attempt in (later, late):
            supervisor_watchdog.charge_restart(self.config, settings, attempt)
        state = supervisor_watchdog.load_watchdog_state(self.config, settings)
        self.assertEqual(state["restart_attempts"], [late, later])
        settings["max_restarts_per_window"] = 9
        self.assertEqual(
            supervisor_watchdog.budget_suppression_reason(state, now, settings), "restart_backoff_active",
        )

    def test_scheduled_run_and_charge_or_refund_do_not_overwrite_each_other(self) -> None:
        """The run has read the restart state and writes it back only after the other one has begun."""
        now = datetime.now(UTC).replace(microsecond=0)
        self.config["watchdog"].update(max_restarts_per_window=1)
        settings = supervisor_watchdog.watchdog_settings(self.config)
        lost = self.attempt(999, 60, now)
        for name, before, after in (("charge_restart", [], [lost]), ("refund_restart", [lost], [])):
            with self.subTest(name):
                supervisor_watchdog.save_watchdog_state(self.config, {"restart_attempts": before}, settings)
                self.write_state({})
                change = threading.Thread(
                    target=getattr(supervisor_watchdog, name), args=(self.config, settings, lost),
                )

                def read_then_overtaken(*_args: object, change=change) -> dict[str, object]:
                    change.start()
                    change.join(timeout=0.5)
                    return self.ok_resource()

                with mock.patch.object(supervisor_watchdog, "resource_snapshot", read_then_overtaken):
                    result = supervisor_watchdog.run_watchdog(self.config)
                change.join(timeout=30)
                state = supervisor_watchdog.load_watchdog_state(self.config, settings)
                self.assertEqual(state["restart_attempts"], after)
                self.assertFalse(state["circuit"]["open"])
                self.assertEqual(result["reason"].endswith("exhausted"), bool(before))

    def test_run_bound_to_a_selection_does_not_wait_for_the_restart_state(self) -> None:
        settings = supervisor_watchdog.watchdog_settings(self.config)
        path = supervisor_watchdog.watchdog_state_path(self.config, settings)
        self.write_state({})
        with supervisor_watchdog.runtime_state_transaction_lock(path), \
             mock.patch.dict(os.environ, {common.RUNTIME_SELECTION_ENV_VAR: self.select(common.ROOT)}), \
             mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()):
            run = threading.Thread(target=supervisor_watchdog.run_watchdog, args=(self.config,), daemon=True)
            run.start()
            run.join(timeout=30)
            self.assertFalse(run.is_alive())

    def test_run_for_a_lost_selection_exits_before_it_reads_or_records_anything(self) -> None:
        lost = self.select(common.ROOT)
        self.select(common.ROOT)
        for token, runs in ((lost, False), (self.select(common.ROOT), True)):
            with self.subTest(runs=runs), \
                 mock.patch.dict(os.environ, {common.RUNTIME_SELECTION_ENV_VAR: token}), \
                 mock.patch.object(sys, "argv", ["supervisor_watchdog.py", "--restart"]), \
                 mock.patch.object(supervisor_watchdog, "authoritative_status_root", return_value=None) as root, \
                 mock.patch.object(supervisor_watchdog, "load_config", return_value=self.config), \
                 mock.patch.object(
                     supervisor_watchdog, "run_watchdog", return_value={"decision": "observe_only", "reason": "test"},
                 ) as run:
                self.assertEqual(supervisor_watchdog.main(), 0 if runs else os.EX_TEMPFAIL)
                self.assertEqual((root.called, run.called), (runs, runs))

    def test_safe_mode_uses_canonical_runtime_state_writer(self) -> None:
        runtime_state = {"workers": {"worker-1": {"status": "running"}}}
        now = datetime.now(UTC)

        with mock.patch.object(supervisor_watchdog, "save_runtime_state") as save_state:
            supervisor_watchdog.enter_watchdog_safe_mode(
                self.config,
                runtime_state,
                now,
                self.config["watchdog"],
                "stale_heartbeat",
            )

        save_state.assert_called_once_with(self.config, runtime_state, enters_safe_mode=True, refusal=None)
        self.assertEqual(runtime_state["watchdog"]["safe_mode_reason"], "stale_heartbeat")


if __name__ == "__main__":
    unittest.main()


class SupervisorPidIdentityTests(unittest.TestCase):
    """A recycled pid must not read as a live supervisor."""

    def test_unrelated_live_process_is_not_the_supervisor(self) -> None:
        # os.getpid() is alive but is the test runner, not `.orchestrator/supervisor.py`.
        # The old check only asked "does this pid exist?", so a stale supervisor.pid
        # whose number had been recycled kept the watchdog in observe_only forever.
        self.assertFalse(common.pid_is_supervisor_process(os.getpid(), common.ROOT))

    def test_dead_and_malformed_pids_are_not_live(self) -> None:
        for value in (None, 0, -1, "", "abc"):
            self.assertFalse(common.pid_is_supervisor_process(value, common.ROOT))

    def test_zombie_child_is_not_alive(self) -> None:
        pid = os.fork()
        if pid == 0:  # pragma: no cover - child exits immediately
            os._exit(0)
        # Do not reap: the child is now a zombie. It keeps /proc/<pid> and still
        # answers kill(0), which is exactly what the cheap liveness checks got wrong.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().split()[2]
            except (OSError, IndexError):
                break
            if state == "Z":
                break
            time.sleep(0.01)
        try:
            self.assertFalse(common.pid_is_alive(pid))
        finally:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass


FAKE_SUPERVISOR = """\
import fcntl, os, pathlib, signal, subprocess, sys, time
if "--ignore-sigterm" in sys.argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
handle = open(pathlib.Path(__file__).resolve().parent / "supervisor.lock", "a+")
try:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(0)
handle.seek(0)
handle.truncate()
handle.write(f"{os.getpid()}\\n")
handle.flush()
while "--work" in sys.argv:
    subprocess.run(["true"])
    time.sleep(0.05)
time.sleep(600)
"""


def wait_until_awaited(state_file: Path) -> None:
    """Return once somebody waits for the transaction lock of ``state_file``."""
    inode = state_file.with_name(f"{state_file.name}.lock").stat().st_ino
    deadline = time.time() + 30.0
    while time.time() < deadline:
        for line in Path("/proc/locks").read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if fields[1] == "->" and fields[6].endswith(f":{inode}"):
                return
        time.sleep(0.01)
    raise AssertionError("nobody waits for the lock")


class StaleSupervisorReplacementTests(unittest.TestCase):
    """A heartbeat-stale supervisor that still holds the singleton lock is replaced."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        # state_file lives in <root>/.orchestrator so the identity root is <root>,
        # which only the fake supervisors below ever run in.
        self.root = Path(self.tmpdir.name).resolve()
        self.orch = self.root / ".orchestrator"
        self.orch.mkdir()
        self.state_file = self.orch / "state.json"
        self.activity_log = self.root / "activity-log.jsonl"
        self.activity_log.write_text("", encoding="utf-8")
        self.script = self.orch / "supervisor.py"
        self.script.write_text(FAKE_SUPERVISOR, encoding="utf-8")
        self.lock_path = self.orch / "supervisor.lock"
        self.config = {
            "paths": {"state_file": str(self.state_file), "activity_log": str(self.activity_log)},
            "watchdog": {
                "state_file": str(self.root / "watchdog-state.json"),
                "metrics_file": str(self.root / "metrics.jsonl"),
                "backoff_schedule_seconds": [0],
                "supervisor_command": [sys.executable, str(self.script)],
            },
        }
        self.write_stale_state()

    def write_stale_state(self) -> None:
        self.state_file.write_text(
            json.dumps({"supervisor": {"last_heartbeat_at": "2026-05-18T13:00:00Z", "lifecycle": "running"}}) + "\n",
            encoding="utf-8",
        )

    def ok_resource(self) -> dict:
        return {
            "disk_free_gb": 10.0,
            "disk_used_percent": 50.0,
            "memory_available_mb": 4096,
            "load_1m": 1.0,
            "active_worker_count": 0,
            "state_parent_writable": True,
        }

    def spawn_old_supervisor(self, *args: str, cwd: Path | None = None) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, str(self.script), *args], cwd=cwd or self.root)
        self.addCleanup(self.kill_and_reap, process.pid)
        deadline = time.time() + 10.0
        while time.time() < deadline and not self.lock_owner() == process.pid:
            time.sleep(0.05)
        self.assertEqual(self.lock_owner(), process.pid)
        self.assertTrue(supervisor_watchdog.supervisor_lock_held(self.config))
        (self.orch / "supervisor.pid").write_text(f"{process.pid}\n", encoding="utf-8")
        return process

    def lock_owner(self) -> int | None:
        try:
            return int(self.lock_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def kill_and_reap(pid: int | None) -> None:
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    def activity_events(self) -> list[dict]:
        return [json.loads(line) for line in self.activity_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_stale_lock_holder_is_stopped_and_replacement_takes_the_lock(self) -> None:
        # SIGTERM is ignored, so this also exercises the SIGKILL escalation.
        old = self.spawn_old_supervisor("--ignore-sigterm")

        with mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)
        self.addCleanup(self.kill_and_reap, result["new_pid"])

        self.assertEqual(result["decision"], "restart_supervisor")
        self.assertEqual(result["reason"], "stale_heartbeat")
        self.assertEqual(result["stopped_pids"], [old.pid])
        self.assertIsNotNone(old.poll())
        new_pid = result["new_pid"]
        deadline = time.time() + 10.0
        while time.time() < deadline and self.lock_owner() != new_pid:
            time.sleep(0.05)
        self.assertEqual(self.lock_owner(), new_pid)
        self.assertTrue(supervisor_watchdog.supervisor_lock_held(self.config))
        replaced = [event for event in self.activity_events() if event["type"] == "supervisor_replaced"]
        self.assertEqual(len(replaced), 1)
        self.assertEqual(
            (replaced[0]["old_pid"], replaced[0]["new_pid"], replaced[0]["reason"]),
            (old.pid, new_pid, "stale_heartbeat"),
        )
        attempt = json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))["restart_attempts"][-1]
        self.assertEqual((attempt["old_pid"], attempt["new_pid"], attempt["stopped_pids"]), (old.pid, new_pid, [old.pid]))

    def run_watchdog(self, meanwhile: Callable[[], object] = lambda: None) -> dict:
        def snapshot(*_: object) -> dict:
            meanwhile()
            return self.ok_resource()

        with mock.patch.object(supervisor_watchdog, "resource_snapshot", snapshot):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)
        self.addCleanup(self.kill_and_reap, result["new_pid"])
        return result

    def run_watchdog_behind(self, meanwhile: Callable[[], object]) -> dict:
        """A supervisor holds the lock of the state while the watchdog decides, and does ``meanwhile`` before it lets go.

        The watchdog has read all it reads outside the lock by then: the kernel lists it as waiting.
        """
        results: list[dict] = []
        waiter = threading.Thread(target=lambda: results.append(self.run_watchdog()))
        with runtime_state.runtime_state_transaction_lock(self.state_file):
            waiter.start()
            wait_until_awaited(self.state_file)
            meanwhile()
        waiter.join(30)
        return results[0]

    def watchdog_state(self) -> dict:
        return json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))

    def write_heartbeat(self, age: int, **recorded: object) -> None:
        at = supervisor_watchdog.isoformat_utc(datetime.now(UTC) - timedelta(seconds=age))
        self.state_file.write_text(
            json.dumps({"supervisor": {"last_heartbeat_at": at, "lifecycle": "running", **recorded}}) + "\n",
            encoding="utf-8",
        )

    def test_only_the_lock_holder_is_stopped_wherever_it_runs(self) -> None:
        # The live layout: the supervisor runs in its own runtime directory, and
        # another service works in the root with a script of the same name.
        runtime, service = self.root / "runtime", self.root / "service"
        runtime.mkdir()
        service.mkdir()
        script = service / "supervisor.py"
        script.write_text("import time\ntime.sleep(600)\n", encoding="utf-8")
        other = subprocess.Popen([sys.executable, str(script)], cwd=self.root)
        self.addCleanup(self.kill_and_reap, other.pid)
        old = self.spawn_old_supervisor(cwd=runtime)
        deadline = time.time() + 10.0
        while time.time() < deadline and not common.pid_is_supervisor_process(other.pid, self.root):
            time.sleep(0.05)
        self.assertEqual(common.iter_supervisor_pids(self.root), [other.pid])

        result = self.run_watchdog()

        self.assertEqual((result["decision"], result["stopped_pids"]), ("restart_supervisor", [old.pid]))
        self.assertIsNotNone(old.poll())
        self.assertIsNone(other.poll())

    def test_a_pid_that_does_not_hold_the_lock_is_not_its_holder(self) -> None:
        old = self.spawn_old_supervisor()
        self.assertEqual(supervisor_watchdog.lock_holder_pid(self.config), old.pid)
        self.lock_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.assertIsNone(supervisor_watchdog.lock_holder_pid(self.config))
        self.lock_path.write_text(f"{old.pid}\n", encoding="utf-8")
        self.kill_and_reap(old.pid)
        self.assertIsNone(supervisor_watchdog.lock_holder_pid(self.config))

    def test_only_an_exclusive_lock_on_the_very_file_and_device_counts(self) -> None:
        pid = os.getpid()
        self.lock_path.write_text(f"{pid}\n", encoding="utf-8")
        found = self.lock_path.stat()
        major, minor, inode = os.major(found.st_dev), os.minor(found.st_dev), found.st_ino
        real_read = Path.read_text
        for case, record, expected in (
            ("held", f"1: FLOCK  ADVISORY  WRITE {pid} {major:02x}:{minor:02x}:{inode} 0 EOF", pid),
            ("another device", f"1: FLOCK  ADVISORY  WRITE {pid} {major + 1:02x}:{minor:02x}:{inode} 0 EOF", None),
            ("another partition", f"1: FLOCK  ADVISORY  WRITE {pid} {major:02x}:{minor + 1:02x}:{inode} 0 EOF", None),
            ("another file", f"1: FLOCK  ADVISORY  WRITE {pid} {major:02x}:{minor:02x}:{inode + 1} 0 EOF", None),
            ("another holder", f"1: FLOCK  ADVISORY  WRITE {pid + 1} {major:02x}:{minor:02x}:{inode} 0 EOF", None),
            ("shared", f"1: FLOCK  ADVISORY  READ {pid} {major:02x}:{minor:02x}:{inode} 0 EOF", None),
            ("only waiting", f"1: -> FLOCK  ADVISORY  WRITE {pid} {major:02x}:{minor:02x}:{inode} 0 EOF", None),
            ("another kind", f"1: POSIX  ADVISORY  WRITE {pid} {major:02x}:{minor:02x}:{inode} 0 EOF", None),
        ):
            def read(path: Path, *args: object, record: str = record, **kwargs: object) -> str:
                return record + "\n" if str(path) == "/proc/locks" else real_read(path, *args, **kwargs)

            with self.subTest(case), mock.patch.object(Path, "read_text", read):
                self.assertEqual(supervisor_watchdog.lock_holder_pid(self.config), expected)

    def test_pressure_does_not_shorten_the_cooldown_of_a_spent_budget(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        # The attempts have left the window by now; only the circuit still holds.
        circuit = {
            "open": True, "reason": "restart_budget_window_exhausted",
            "opened_at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=1000)),
            "until": supervisor_watchdog.isoformat_utc(now + timedelta(seconds=800)),
        }
        attempts = [
            {"at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=age)), "new_pid": age} for age in (1100, 1050)
        ]
        (self.root / "watchdog-state.json").write_text(
            json.dumps({"circuit": circuit, "restart_attempts": attempts}), encoding="utf-8",
        )
        pressed = {**self.ok_resource(), "load_1m": 999.0}
        with mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=pressed):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)
        self.assertEqual(result["reason"], "resource_pressure:load_above_threshold")
        self.assertEqual(self.watchdog_state()["circuit"], circuit)

        result = self.run_watchdog()

        self.assertEqual((result["decision"], result["reason"]), ("suppress_restart", "watchdog_circuit_open"))
        self.assertEqual(self.watchdog_state()["circuit"], circuit)

        # Once it has run out, pressure opens its own, which closes with it.
        state = self.watchdog_state()
        state["circuit"]["until"] = supervisor_watchdog.isoformat_utc(now - timedelta(seconds=1))
        (self.root / "watchdog-state.json").write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=pressed):
            supervisor_watchdog.run_watchdog(self.config, restart=True)
        self.assertEqual(self.watchdog_state()["circuit"]["reason"], "resource_pressure:load_above_threshold")
        self.assertEqual(self.run_watchdog()["decision"], "restart_supervisor")

    def test_long_loop_that_gets_on_is_left_running_up_to_a_limit(self) -> None:
        old = self.spawn_old_supervisor("--work")
        self.write_heartbeat(60)
        self.assertEqual(self.run_watchdog()["reason"], "supervisor_healthy")
        first = self.watchdog_state()["loop_progress"]["mark"]
        deadline = time.time() + 10.0
        while time.time() < deadline and common.finished_commands_mark(old.pid) == first:
            time.sleep(0.05)

        self.write_heartbeat(1200)
        result = self.run_watchdog()

        self.assertEqual((result["decision"], result["reason"]), ("observe_only", "supervisor_busy"))
        self.assertIsNone(old.poll())
        self.assertEqual(self.watchdog_state()["restart_attempts"], [])

        self.write_heartbeat(3700)
        result = self.run_watchdog()
        self.assertEqual((result["decision"], result["reason"]), ("restart_supervisor", "stale_heartbeat"))
        self.assertEqual(result["stopped_pids"], [old.pid])

    def test_hung_loop_is_replaced_once_its_last_progress_is_too_old(self) -> None:
        old = self.spawn_old_supervisor()
        mark, started = common.finished_commands_mark(old.pid), common.process_started(old.pid)
        self.write_heartbeat(1200)
        for idle, expected in ((200, ("observe_only", "supervisor_busy")), (300, ("restart_supervisor", "stale_heartbeat"))):
            with self.subTest(idle=idle):
                at = supervisor_watchdog.isoformat_utc(datetime.now(UTC) - timedelta(seconds=idle))
                (self.root / "watchdog-state.json").write_text(
                    json.dumps({"loop_progress": {"pid": old.pid, "started": started, "mark": mark, "at": at}}),
                    encoding="utf-8",
                )
                result = self.run_watchdog()
                self.assertEqual((result["decision"], result["reason"]), expected)

    def test_heartbeat_shows_progress_and_the_loop_start_only_how_long_it_takes(self) -> None:
        # (loop started, last heartbeat, loop finished, last command progress) seconds ago, and the
        # number of the loop started last and of the one finished last, if the version numbers them.
        healthy, busy = ("observe_only", "supervisor_healthy"), ("observe_only", "supervisor_busy")
        stale, too_long = ("restart_supervisor", "stale_heartbeat"), ("restart_supervisor", "long_loop")
        cases = (
            ("681s loop that gets on", (681, 30, None, 30), (2, 1), healthy),
            ("heartbeat at 3400, probe at 3700", (3700, 300, None, 10), (2, 1), too_long),
            ("older than a heartbeat may be, but gets on", (1200, 300, None, 300), (2, 1), healthy),
            ("long stage with recent commands", (1300, 1000, None, 10), (2, 1), busy),
            ("stalled after its last stage", (1300, 1000, None, 300), (2, 1), stale),
            ("long stage past the cap", (3700, 1000, None, 10), (2, 1), stale),
            ("finished loop, idle between loops", (4000, 30, 30, 30), (2, 2), healthy),
            ("began in the second the last one ended", (3700, 300, 3700, 10), (2, 1), too_long),
            ("ended in the second it began, recorded late", (3700, 300, 3700, 300), (2, 2), healthy),
            ("ended in the second it began, silent since", (3700, 3700, 3700, 10), (2, 2), stale),
            ("no loop numbers, fresh heartbeat", (3700, 300, None, 300), None, healthy),
            ("no loop numbers, recent commands", (3500, 3500, None, 10), None, busy),
            ("no loop numbers, past the cap", (3700, 3700, None, 10), None, stale),
        )
        for case, (started_ago, heartbeat_ago, finished_ago, idle), numbers, expected in cases:
            with self.subTest(case):
                old = self.spawn_old_supervisor()
                now = datetime.now(UTC)
                recorded: dict[str, object] = {
                    "last_loop_started_at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=started_ago)),
                    "last_loop_finished_at": (
                        None if finished_ago is None
                        else supervisor_watchdog.isoformat_utc(now - timedelta(seconds=finished_ago))
                    ),
                }
                if numbers is not None:
                    recorded["last_loop_seq"], recorded["last_finished_loop_seq"] = numbers
                self.write_heartbeat(heartbeat_ago, **recorded)
                mark, started = common.finished_commands_mark(old.pid), common.process_started(old.pid)
                at = supervisor_watchdog.isoformat_utc(now - timedelta(seconds=idle))
                (self.root / "watchdog-state.json").write_text(
                    json.dumps({"loop_progress": {"pid": old.pid, "started": started, "mark": mark, "at": at}}),
                    encoding="utf-8",
                )
                result = {"new_pid": None}
                try:
                    result = self.run_watchdog()
                    self.assertEqual((result["decision"], result["reason"]), expected)
                    self.assertEqual(result["stopped_pids"], [old.pid] if expected[0] == "restart_supervisor" else [])
                finally:
                    # Each case starts with the lock free, whatever the one before decided.
                    self.kill_and_reap(result["new_pid"])
                    self.kill_and_reap(old.pid)

    def test_a_recorded_process_is_named_whatever_the_clock_says(self) -> None:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        kept, replaced = ("observe_only", "supervisor_healthy"), ("restart_supervisor", "stale_heartbeat")
        too_long = ("restart_supervisor", "long_loop")
        loop = {"last_loop_seq": 2, "last_finished_loop_seq": 1}
        # The pid is the holder's in every case, and so is the start unless it says otherwise. The holder has just
        # started. (recorded beside the pid, heartbeat age, loop age or None between loops) -> decision.
        own, other_boot = {"boot_id": boot_id}, {"boot_id": "an-earlier-boot"}
        cases = (
            ("own, stale", own, 1200, None, replaced),
            ("own, in a fast loop", own, 5, 5, kept),
            ("own, past the cap", own, 5, 3700, too_long),
            ("own, clock set back since", own, -3600, None, kept),
            ("earlier boot, stale", other_boot, 1200, None, kept),
            ("earlier boot, past the cap", other_boot, 5, 3700, kept),
            ("earlier boot, ahead of the clock", other_boot, -3600, -3600, kept),
            ("earlier start, stale", {**own, "earlier": 1}, 1200, None, kept),
            ("earlier start, ahead of the clock", {**own, "earlier": 1}, -3600, None, kept),
            ("no boot recorded, before the holder", {}, 1200, None, kept),
            ("no boot recorded, the holder's", {}, 0, 0, kept),
            ("nothing recorded, before the holder", None, 1200, None, kept),
        )
        for case, recorded, age, loop_age, expected in cases:
            with self.subTest(case):
                old = self.spawn_old_supervisor()
                (self.root / "watchdog-state.json").write_text("{}", encoding="utf-8")
                fields: dict[str, object] = {"pid": old.pid}
                if recorded is not None:
                    earlier = recorded.get("earlier", 0)
                    fields["process"] = {
                        "pid": old.pid, "started": common.process_started(old.pid) - earlier,
                        **{name: value for name, value in recorded.items() if name != "earlier"},
                    }
                if loop_age is not None:
                    fields.update(loop, last_loop_started_at=supervisor_watchdog.isoformat_utc(
                        datetime.now(UTC) - timedelta(seconds=loop_age)
                    ))
                self.write_heartbeat(age, **fields)
                result = {"new_pid": None}
                try:
                    result = self.run_watchdog()
                    self.assertEqual((result["decision"], result["reason"]), expected)
                    self.assertEqual(result["stopped_pids"], [old.pid] if expected[0] == "restart_supervisor" else [])
                    self.assertEqual(old.poll() is None, expected == kept)
                finally:
                    self.kill_and_reap(result["new_pid"])
                    self.kill_and_reap(old.pid)

    def test_an_earlier_record_does_not_hide_that_this_one_never_records_its_own(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        ticks, pid = os.sysconf("SC_CLK_TCK"), 4242
        settings = supervisor_watchdog.watchdog_settings(self.config)
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        for running_for, healthy in ((600, True), (1200, False)):
            started = int((time.clock_gettime(time.CLOCK_BOOTTIME) - running_for) * ticks)
            for case, process, age in (
                ("earlier boot, fresh", {"started": started, "boot_id": "an-earlier-boot"}, 0),
                ("earlier boot, ahead of the clock", {"started": started, "boot_id": "an-earlier-boot"}, -3600),
                ("earlier start, fresh", {"started": started - 1, "boot_id": boot_id}, 0),
                ("no boot, before it started", {"started": started}, 9000),
            ):
                with self.subTest(case, running_for=running_for):
                    recorded = {"supervisor": {
                        "pid": pid, "process": {"pid": pid, **process}, "lifecycle": "running",
                        "last_heartbeat_at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=age)),
                    }}
                    judged = supervisor_watchdog.state_of_holder(recorded, (pid, started), now)
                    health = supervisor_watchdog.evaluate_supervisor_health(judged, pid, True, now, settings)
                    self.assertEqual(health["healthy"], healthy, health)
            # Its own heartbeat counts whatever else the record leaves out, or the watchdog cannot read.
            for unread, process in (
                (False, {"started": started, "boot_id": boot_id}), (False, {"started": started}), (False, {}),
                (True, {"started": started, "boot_id": boot_id}),
            ):
                with self.subTest("own", running_for=running_for, unread=unread, process=process):
                    recorded = {"supervisor": {
                        "pid": pid, "process": {"pid": pid, **process}, "last_heartbeat_at": supervisor_watchdog.isoformat_utc(now),
                    }}
                    missing = self.root / ("no-such-file" if unread else "boot_id")
                    if not unread:
                        missing.write_text(boot_id + "\n", encoding="ascii")
                    with mock.patch.object(runtime_state, "BOOT_ID_PATH", missing):
                        self.assertIs(supervisor_watchdog.state_of_holder(recorded, (pid, started), now), recorded)

    def test_progress_of_another_process_is_none_of_this_one(self) -> None:
        old = self.spawn_old_supervisor()
        now = datetime.now(UTC).replace(microsecond=0)
        holder = supervisor_watchdog.lock_holder(self.config)
        pid, started = old.pid, common.process_started(old.pid)
        self.assertEqual(holder, (pid, started))
        for case, other in (
            ("another pid", {"pid": pid + 1, "started": started}), ("the same pid, reused", {"pid": pid, "started": started - 1}),
            ("the same pid and start, earlier boot", {"pid": pid, "started": started, "boot_id": "an-earlier-boot"}),
        ):
            with self.subTest(case):
                state = {"loop_progress": {**other, "mark": -1, "at": supervisor_watchdog.isoformat_utc(now)}}
                self.assertIsNone(supervisor_watchdog.observe_loop_progress(state, holder, now))
                self.assertIsNone(supervisor_watchdog.observe_loop_progress(state, holder, now))
        self.assertIsNone(supervisor_watchdog.observe_loop_progress(state, None, now))
        self.assertIsNone(state["loop_progress"])

    def hand_over(self, old: subprocess.Popen) -> subprocess.Popen:
        """``old`` exits, and another supervisor takes the lock and records its own heartbeat."""
        self.kill_and_reap(old.pid)
        new = self.spawn_old_supervisor()
        self.write_heartbeat(0, pid=new.pid)
        return new

    def test_who_takes_the_lock_after_the_judgement_is_not_stopped_for_it(self) -> None:
        for moment in ("before the decision", "after the last check"):
            with self.subTest(moment):
                old = self.spawn_old_supervisor()
                self.write_heartbeat(1200, pid=old.pid)
                (self.root / "watchdog-state.json").write_text("{}", encoding="utf-8")
                taken: list[subprocess.Popen] = []

                def take_over(*_: object, old=old, taken=taken, **__: object) -> None:
                    taken.append(self.hand_over(old))

                with mock.patch.object(supervisor_watchdog, "state_of_holder", lambda state, *_: state):
                    if moment == "before the decision":
                        result = self.run_watchdog(take_over)
                        expected = ("observe_only", "supervisor_changed:stale_heartbeat")
                        self.assertEqual(self.watchdog_state()["restart_attempts"], [])
                    else:
                        with mock.patch.object(supervisor_watchdog, "enter_watchdog_safe_mode", take_over):
                            result = self.run_watchdog()
                        expected = ("suppress_restart", "old_supervisor_not_stopped:stale_heartbeat")

                self.assertEqual((result["decision"], result["reason"]), expected)
                self.assertEqual((result["stopped_pids"], result["new_pid"]), ([], None))
                self.assertIsNone(taken[0].poll())
                # Judged by its own heartbeat, it is healthy.
                self.assertEqual(self.run_watchdog()["reason"], "supervisor_healthy")
                self.kill_and_reap(taken[0].pid)

    def test_a_verdict_on_a_loop_is_dropped_once_the_same_process_has_got_on(self) -> None:
        # What is recorded: (loop started, last heartbeat) seconds ago, and (loop started last, finished last).
        too_long, stale = ((3700, 50), (2, 1)), ((1300, 1000), (2, 1))
        cases = (
            ("finished it", too_long, ((3700, 0), (2, 2)), "supervisor_got_on:long_loop"),
            ("finished it and is in the next", too_long, ((0, 0), (3, 2)), "supervisor_got_on:long_loop"),
            ("still in it, with a newer heartbeat", too_long, ((3700, 0), (2, 1)), None),
            ("still in it", too_long, too_long, None),
            ("silent, finished it", stale, ((1300, 0), (2, 2)), "supervisor_got_on:stale_heartbeat"),
            ("silent, finished it, late to be seen", stale, ((1300, 950), (2, 2)), "supervisor_got_on:stale_heartbeat"),
            ("silent, with a newer heartbeat", stale, ((1300, 0), (2, 1)), "supervisor_got_on:stale_heartbeat"),
            ("silent, with one that is as old", stale, ((1300, 950), (2, 1)), None),
            ("silent and past the cap, with a newer heartbeat", ((3700, 1000), (2, 1)), ((3700, 0), (2, 1)), None),
            ("silent still", stale, stale, None),
            ("cannot be read any more", stale, None, "state_unreadable:stale_heartbeat"),
        )
        for run, (case, judged, since, kept_for) in product((self.run_watchdog, self.run_watchdog_behind), cases):
            with self.subTest(case, run=run.__name__):
                old = self.spawn_old_supervisor()
                (self.root / "watchdog-state.json").write_text("{}", encoding="utf-8")
                process = runtime_state.supervisor_process_record(old.pid, common.process_started(old.pid))

                def record(state, process=process) -> None:
                    if state is None:
                        self.state_file.write_text("{", encoding="utf-8")
                        return
                    (started_ago, heartbeat_ago), (started, finished) = state
                    self.write_heartbeat(
                        heartbeat_ago, **process, last_loop_seq=started, last_finished_loop_seq=finished,
                        last_loop_started_at=supervisor_watchdog.isoformat_utc(
                            datetime.now(UTC) - timedelta(seconds=started_ago)
                        ),
                    )

                recorded: list[str] = []

                def get_on(since=since, record=record, recorded=recorded) -> None:
                    record(since)
                    recorded.append(self.state_file.read_text(encoding="utf-8"))

                record(judged)
                result = {"new_pid": None}
                try:
                    result = run(get_on)
                    if kept_for is None:
                        self.assertEqual(
                            (result["decision"], result["stopped_pids"]), ("restart_supervisor", [old.pid])
                        )
                        self.assertEqual(result["reason"], "long_loop" if judged is too_long else "stale_heartbeat")
                        self.assertEqual(len(self.watchdog_state()["restart_attempts"]), 1)
                        continue
                    self.assertEqual((result["decision"], result["reason"]), ("observe_only", kept_for))
                    self.assertEqual((result["stopped_pids"], result["new_pid"]), ([], None))
                    self.assertIsNone(old.poll())
                    # Neither safe mode nor anything else is written, and the restart budget is as it was.
                    self.assertEqual(self.state_file.read_text(encoding="utf-8"), recorded[0])
                    self.assertEqual(self.watchdog_state()["restart_attempts"], [])
                    self.assertFalse(self.watchdog_state()["circuit"].get("open"))
                finally:
                    self.kill_and_reap(result["new_pid"])
                    self.kill_and_reap(old.pid)

    def test_a_verdict_falls_with_the_process_it_is_on(self) -> None:
        def stops(old):
            process = runtime_state.supervisor_process_record(old.pid, common.process_started(old.pid))
            self.write_heartbeat(0, **process, lifecycle="stopping")

        def is_gone(old):
            self.kill_and_reap(old.pid)

        cases = (
            ("is stopping", False, stops, "supervisor_got_on:stale_heartbeat"),
            ("is gone", False, is_gone, "supervisor_stopped:stale_heartbeat"),
            ("is gone, another has the lock", False, self.hand_over, "supervisor_changed:stale_heartbeat"),
            ("was gone, another has the lock", True, self.hand_over, "supervisor_changed:pid_not_alive"),
            ("was gone", True, is_gone, None),
        )
        for run, (case, was_gone, meanwhile, kept_for) in product((self.run_watchdog, self.run_watchdog_behind), cases):
            with self.subTest(case, run=run.__name__):
                old = self.spawn_old_supervisor()
                (self.root / "watchdog-state.json").write_text("{}", encoding="utf-8")
                process = runtime_state.supervisor_process_record(old.pid, common.process_started(old.pid))
                self.write_heartbeat(1200, **process)
                if was_gone:
                    self.kill_and_reap(old.pid)
                came: list[object] = []
                result = {"new_pid": None}
                try:
                    with mock.patch.object(supervisor_watchdog, "terminate_supervisor_processes") as signalled:
                        result = run(lambda meanwhile=meanwhile, old=old, came=came: came.append(meanwhile(old)))
                    signalled.assert_not_called()
                    if kept_for is None:
                        self.assertEqual((result["decision"], result["reason"]), ("restart_supervisor", "pid_not_alive"))
                        self.assertEqual(len(self.watchdog_state()["restart_attempts"]), 1)
                        continue
                    self.assertEqual((result["decision"], result["reason"]), ("observe_only", kept_for))
                    self.assertIsNone(result["new_pid"])
                    self.assertNotIn("watchdog", json.loads(self.state_file.read_text(encoding="utf-8")))
                    self.assertEqual(self.watchdog_state()["restart_attempts"], [])
                    self.assertFalse(self.watchdog_state()["circuit"].get("open"))
                finally:
                    for process in (old, came[0] if came else None):
                        if process is not None:
                            self.kill_and_reap(process.pid)
                    self.kill_and_reap(result["new_pid"])

    def test_a_reused_pid_is_not_signalled_for_its_predecessor(self) -> None:
        old = self.spawn_old_supervisor()
        predecessor = (old.pid, common.process_started(old.pid) - 1)
        self.assertEqual(common.terminate_supervisor_processes(self.root, only=dict([predecessor])), {})
        self.assertEqual(supervisor_watchdog.stop_live_supervisor(self.config, predecessor, 0.0), ({}, False))
        self.assertEqual(supervisor_watchdog.stop_live_supervisor(self.config, None, 0.0), ({}, False))
        self.assertIsNone(old.poll())

    def test_heartbeat_of_a_predecessor_is_not_held_against_a_new_holder(self) -> None:
        old = self.spawn_old_supervisor()
        # It has the lock and has not recorded itself yet, also if it got the same pid.
        for recorded in (old.pid + 1, old.pid):
            with self.subTest(recorded=recorded):
                self.write_heartbeat(1200, pid=recorded)
                before = self.state_file.read_bytes()
                self.assertEqual(self.run_watchdog()["reason"], "supervisor_healthy")
                self.assertEqual(self.state_file.read_bytes(), before)
        # One that never does is judged by how long it has been running.
        now = datetime.now(UTC).replace(microsecond=0)
        ticks = os.sysconf("SC_CLK_TCK")
        for running_for, expected in ((600, True), (1200, False)):
            holder = (old.pid, int((time.clock_gettime(time.CLOCK_BOOTTIME) - running_for) * ticks))
            state = {"supervisor": {"pid": old.pid + 1, "last_heartbeat_at": "2026-05-18T13:00:00Z"}}
            health = supervisor_watchdog.evaluate_supervisor_health(
                supervisor_watchdog.state_of_holder(state, holder, now), old.pid, True, now,
                supervisor_watchdog.watchdog_settings(self.config),
            )
            self.assertEqual(health["healthy"], expected, health)

    def test_a_command_within_its_own_limit_is_no_stall(self) -> None:
        # The limits of the example config: the archive script may take 180s, other commands 30s.
        self.config["supervisor"] = {"external_command_timeout_seconds": 30}
        old = self.spawn_old_supervisor()
        mark, started = common.finished_commands_mark(old.pid), common.process_started(old.pid)
        self.write_heartbeat(960)
        for idle, expected in ((120, "supervisor_busy"), (180, "supervisor_busy"), (245, "stale_heartbeat")):
            with self.subTest(idle=idle):
                at = supervisor_watchdog.isoformat_utc(datetime.now(UTC) - timedelta(seconds=idle))
                (self.root / "watchdog-state.json").write_text(
                    json.dumps({"loop_progress": {"pid": old.pid, "started": started, "mark": mark, "at": at}}),
                    encoding="utf-8",
                )
                self.assertEqual(self.run_watchdog()["reason"], expected)

    def test_stall_limit_follows_the_longest_command(self) -> None:
        for config, expected in (
            ({}, 240), ({"supervisor": {"external_command_timeout_seconds": 300}}, 360),
            ({"auto_commit_archive": {"script_timeout_seconds": 400}}, 460),
            ({"auto_commit_archive": {"script_timeout_seconds": 20}}, 180),
            ({"worker_worktrees": {"git_network_timeout_seconds": 500}}, 560),
            ({"watchdog": {"loop_stall_seconds": 90}}, 90),
        ):
            with self.subTest(config=config):
                self.assertEqual(supervisor_watchdog.watchdog_settings(config)["loop_stall_seconds"], expected)

    def test_backoff_counts_from_the_last_attempt_that_started_one(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        settings = supervisor_watchdog.watchdog_settings({})
        self.assertEqual(settings["backoff_schedule_seconds"][0], 30)

        def attempt(age: int, **recorded: object) -> dict:
            return {"at": supervisor_watchdog.isoformat_utc(now - timedelta(seconds=age)), **recorded}

        for case, attempts, expected in (
            ("started none", [attempt(10, new_pid=None)], None),
            ("started one", [attempt(10, new_pid=7)], "restart_backoff_active"),
            ("an older version does not say", [attempt(10)], "restart_backoff_active"),
            ("started one before that", [attempt(20, new_pid=7), attempt(10, new_pid=None)], "restart_backoff_active"),
            ("started one long before that", [attempt(40, new_pid=7), attempt(10, new_pid=None)], None),
        ):
            with self.subTest(case):
                self.assertEqual(
                    supervisor_watchdog.budget_suppression_reason({"restart_attempts": attempts}, now, settings), expected,
                )
        self.config["watchdog"]["backoff_schedule_seconds"] = [30]
        (self.root / "watchdog-state.json").write_text(
            json.dumps({"restart_attempts": [attempt(10, new_pid=None)]}), encoding="utf-8",
        )
        self.assertEqual(self.run_watchdog()["decision"], "restart_supervisor")

    def test_attempts_that_started_none_do_not_keep_a_gone_supervisor_down(self) -> None:
        self.spawn_old_supervisor()
        with mock.patch.object(supervisor_watchdog, "terminate_supervisor_processes", return_value={4242: False}):
            for _ in range(3):
                self.assertEqual(self.run_watchdog()["reason"], "old_supervisor_not_stopped:stale_heartbeat")
        self.assertFalse(self.watchdog_state()["circuit"]["open"])
        self.kill_and_reap(self.lock_owner())

        self.assertEqual(self.run_watchdog()["decision"], "restart_supervisor")

    def test_only_a_pressure_circuit_closes_once_the_pressure_is_gone(self) -> None:
        for reason, expected in (
            ("resource_pressure:load_above_threshold", "restart_supervisor"),
            ("restart_budget_window_exhausted", "suppress_restart"),
        ):
            with self.subTest(reason):
                now = datetime.now(UTC)
                (self.root / "watchdog-state.json").write_text(
                    json.dumps({"circuit": {
                        "open": True, "reason": reason, "opened_at": supervisor_watchdog.isoformat_utc(now),
                        "until": supervisor_watchdog.isoformat_utc(now + timedelta(seconds=1800)),
                    }}), encoding="utf-8",
                )
                result = self.run_watchdog()
                self.assertEqual(result["decision"], expected)
                self.kill_and_reap(result["new_pid"])

    def test_unstoppable_supervisor_blocks_second_supervisor(self) -> None:
        self.spawn_old_supervisor()

        with (
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(supervisor_watchdog, "terminate_supervisor_processes", return_value={4242: False}),
            mock.patch.object(supervisor_watchdog, "start_supervisor") as start,
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        start.assert_not_called()
        self.assertEqual(result["decision"], "suppress_restart")
        self.assertEqual(result["reason"], "old_supervisor_not_stopped:stale_heartbeat")
        self.assertIsNone(result["new_pid"])
        events = self.activity_events()
        self.assertEqual(events[-1]["type"], "supervisor_restart_suppressed")
        self.assertEqual(events[-1]["reason"], "old_supervisor_not_stopped:stale_heartbeat")
        self.assertFalse(any(event["type"] == "supervisor_replaced" for event in events))
        attempts = json.loads((self.root / "watchdog-state.json").read_text(encoding="utf-8"))["restart_attempts"]
        self.assertEqual(attempts[-1]["new_pid"], None)

    def test_unidentified_lock_holder_is_never_signalled(self) -> None:
        # The lock is held by this test runner, which is not a supervisor of the
        # identity root; it must neither be killed nor be joined by a second one.
        handle = open(self.lock_path, "a+", encoding="utf-8")
        self.addCleanup(handle.close)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        with (
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(common.os, "kill") as kill,
            mock.patch.object(supervisor_watchdog, "start_supervisor") as start,
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        # kill(pid, 0) is pid_is_alive's existence probe, not a signal.
        self.assertEqual([c for c in kill.call_args_list if c.args[1] != 0], [])
        start.assert_not_called()
        self.assertEqual(result["decision"], "suppress_restart")
        self.assertEqual(result["reason"], "old_supervisor_not_stopped:stale_heartbeat")
        self.assertEqual(result["stopped_pids"], [])

    def test_dry_run_sends_no_signal(self) -> None:
        old = self.spawn_old_supervisor()

        with (
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(common.os, "kill") as kill,
            mock.patch.object(supervisor_watchdog, "start_supervisor") as start,
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True, dry_run=True)

        # kill(pid, 0) is pid_is_alive's existence probe, not a signal.
        self.assertEqual([c for c in kill.call_args_list if c.args[1] != 0], [])
        start.assert_not_called()
        self.assertEqual(result["decision"], "restart_supervisor")
        self.assertEqual(result["reason"], "dry_run:stale_heartbeat")
        self.assertIsNone(old.poll())

    def test_healthy_supervisor_is_left_running(self) -> None:
        old = self.spawn_old_supervisor()
        self.state_file.write_text(
            json.dumps({"supervisor": {"last_heartbeat_at": supervisor_watchdog.utc_now(), "lifecycle": "running"}}) + "\n",
            encoding="utf-8",
        )

        with (
            mock.patch.object(supervisor_watchdog, "resource_snapshot", return_value=self.ok_resource()),
            mock.patch.object(supervisor_watchdog, "terminate_supervisor_processes") as terminate,
            mock.patch.object(supervisor_watchdog, "start_supervisor") as start,
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)

        terminate.assert_not_called()
        start.assert_not_called()
        self.assertEqual(result["decision"], "observe_only")
        self.assertEqual(result["reason"], "supervisor_healthy")
        self.assertIsNone(old.poll())
        self.assertTrue(supervisor_watchdog.supervisor_pid_is_live(self.config, old.pid))
