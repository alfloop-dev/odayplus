from __future__ import annotations

import contextlib
import fcntl
import io
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import rollout_supervisor_runtime as rollout
import supervisor_watchdog_install

SHA = "1" * 40
# Only how long a process that is being waited for may take on a loaded host; nothing waits it out.
PATIENCE_SECONDS = 90.0
# The limits operators get; the harness replaces the first with its own patience.
USUAL_DEADLINE = rollout.LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS
FINAL_DEADLINE = rollout.FIRST_LOOP_TIMEOUT_SECONDS
STALL = rollout.FIRST_LOOP_STALL_SECONDS
# The rollout must not depend on how busy the host running this test is.
ANY_HOST = {
    "min_disk_free_gb": 0.0,
    "max_disk_used_percent": 100.0,
    "min_memory_available_mb": 0,
    "max_load_1m": 100000.0,
    "max_active_workers": 1000,
}


def prepare_rollout(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
    source = tmp_path / "source"
    source.mkdir()
    (source / ".git").mkdir()
    parent = tmp_path / "runtimes"
    parent.mkdir()
    target = parent / f"oday-plus-supervisor-runtime-{SHA[:12]}"
    target.mkdir()
    previous = tmp_path / "previous"
    previous.mkdir()
    link = tmp_path / "runtime-current"
    link.symlink_to(previous)
    status_root = tmp_path / "status"
    (status_root / "scripts").mkdir(parents=True)
    (status_root / ".orchestrator").mkdir()
    (status_root / ".orchestrator" / "config.json").write_text(json.dumps({"paths": {
        "state_file": ".orchestrator/state.json",
        "status_file": "ai-status.json",
        "activity_log": ".orchestrator/activity.jsonl",
    }}) + "\n")
    return source, parent, target, previous, link, status_root


def fake_git(repo: Path, *args: str) -> str:
    if args[:2] == ("fetch", "--quiet"):
        return ""
    if args == ("rev-parse", "origin/dev") or args == ("rev-parse", "HEAD"):
        return SHA
    if args == ("rev-parse", "--abbrev-ref", "HEAD"):
        return f"runtime-live-{SHA[:12]}"
    if args == ("rev-list", "--count", "HEAD..origin/dev"):
        return "0"
    raise AssertionError((repo, args))


def same_repository(source: Path, target: Path) -> bool:
    # The stand-in source and runtimes are plain directories; repository identity
    # is proven with real Git in ProtectedRolloutPreflightTests.
    return True


def replace_link(link: Path, runtime: Path) -> None:
    """Select ``runtime`` whatever is selected, as an operator or an older rollout does."""
    temporary = link.with_name("elsewhere")
    temporary.symlink_to(runtime)
    os.replace(temporary, link)


def rollout_args(source: Path, parent: Path, link: Path, status_root: Path) -> list[str]:
    return [
        "--source-root",
        str(source),
        "--runtime-link",
        str(link),
        "--runtime-parent",
        str(parent),
        "--status-root",
        str(status_root),
        "--watchdog-pid-file",
        str(status_root / ".orchestrator" / "supervisor.pid"),
    ]


# Stands in for the real supervisor's startup contract only: the singleton lock,
# the selection it was started for (common.py is real; test_supervisor.py holds
# main() to the same order), the pid file and what one completed loop stamps
# into the runtime state.  It stamps that through the real runtime state writer,
# as the supervisor does: what it read earlier never puts back a safe mode the
# watchdog has taken back since.  With ``orders`` its first loop goes on until the
# test ends it, and it carries out what it reads from that file meanwhile.  The
# watchdog, its budget state and the process identity checks around it are real.
FAKE_SUPERVISOR = """\
import fcntl, hashlib, json, os, pathlib, subprocess, sys, time

behaviour = json.loads(pathlib.Path(".orchestrator/fake-supervisor.json").read_text())
if behaviour.get("exit_at_once"):
    sys.exit(0)
sys.path.insert(0, ".orchestrator")
orchestrator = pathlib.Path(os.environ["ORCH_STATUS_ROOT"]) / ".orchestrator"
lock = open(orchestrator / "supervisor.lock", "a+")
try:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(0)
if "ORCH_RUNTIME_SELECTION" in os.environ:
    import common
    if common.runtime_selection_refusal():
        sys.exit(75)
(orchestrator / "supervisor.pid").write_text(f"{os.getpid()}\\n")
if behaviour.get("starts"):
    with open(behaviour["starts"], "a") as handle:
        handle.write(os.getcwd() + "\\n")
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
state_file = orchestrator / "state.json"
orders = behaviour.get("orders") and pathlib.Path(behaviour["orders"])
record = {
    "pid": os.getpid(),
    "lifecycle": behaviour.get("lifecycle", "running"),
    "started_at": now,
    "last_heartbeat_at": now,
    "last_loop_started_at": now,
    "last_loop_seq": 1,
    "last_finished_loop_seq": 0 if orders else 1,
    "last_loop_finished_at": None if orders else now,
    "last_loop_error": None,
    "last_successful_loop_at": None if orders else now,
    "loaded_code_sha": behaviour["sha"],
    "loaded_config_digest": hashlib.sha256(pathlib.Path(os.environ["ORCH_CONFIG_PATH"]).read_bytes()).hexdigest()[:16],
}
import common, runtime_state
config = common.load_config_for_status_root(common.authoritative_status_root())
record.update(runtime_state.supervisor_process_record(os.getpid(), common.process_started(os.getpid())))
def save(**how):
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    state["supervisor"] = record
    runtime_state.save_runtime_state(config, state, **how)
save(takes_over=True)
while orders:
    time.sleep(0.005)
    if orders.exists():
        order = json.loads(orders.read_text())
        if order.get("command"):
            subprocess.run(["true"], check=True)
        if order.get("flock"):
            fcntl.flock(lock, order["flock"])
        if order.get("fork"):
            child = os.fork()
            if not child:
                time.sleep(600)
                os._exit(0)
        if order.get("reap"):
            os.kill(child, 9)
            os.waitpid(child, 0)
        record.update(order.get("record", {}))
        save()
        orders.unlink()
time.sleep(600)
"""


class WatchdogRolloutHarness(unittest.TestCase):
    """Through the real entry, with the real watchdog as a real process."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source, self.parent, self.target, self.previous, self.link, self.status_root = prepare_rollout(self.root)
        self.orchestrator = self.status_root / ".orchestrator"
        self.state_file = self.orchestrator / "state.json"
        self.pid_file = self.orchestrator / "supervisor.pid"
        self.watchdog_state = self.orchestrator / "watchdog-state.json"
        self.config_file = self.orchestrator / "config.json"
        self.launcher = self.status_root / "scripts" / "ai-status.sh"
        self.launcher.write_text("old writer\n")
        self.other = self.root / "other-runtime"
        self.crontab: list[str] = []
        self.write_config()
        for runtime in (self.previous, self.target, self.other):
            self.install_runtime(runtime)
        self.spawned: list[subprocess.Popen] = []
        self.addCleanup(self.stop_everything)
        for patcher in (
            mock.patch.object(rollout, "git", fake_git),
            mock.patch.object(rollout, "clean", return_value=True),
            mock.patch.object(rollout.worktree_cleanliness, "shares_git_common_dir", same_repository),
            # The host's own schedule never decides a test.
            mock.patch.object(supervisor_watchdog_install, "current_crontab", lambda: self.crontab),
            mock.patch.object(supervisor_watchdog_install, "systemd_unit_dir", lambda: self.root / "units"),
            mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_POLL_SECONDS", 0.05),
            mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS", PATIENCE_SECONDS),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stdout = io.StringIO()

    def write_config(self, **watchdog: object) -> None:
        settings = {
            "state_file": str(self.watchdog_state),
            "metrics_file": str(self.orchestrator / "watchdog-metrics.jsonl"),
            "restart_budget_window_seconds": 900,
            "max_restarts_per_window": 3,
            "max_restarts_per_hour": 6,
            "backoff_schedule_seconds": [0],
            "circuit_cooldown_seconds": 1800,
            **ANY_HOST,
            **watchdog,
        }
        self.config_file.write_text(
            json.dumps(
                {
                    "paths": {
                        "state_file": ".orchestrator/state.json",
                        "status_file": "ai-status.json",
                        "activity_log": ".orchestrator/activity.jsonl",
                    },
                    "watchdog": settings,
                }
            )
            + "\n"
        )

    def install_runtime(self, runtime: Path, *, sha: str = SHA, **behaviour: object) -> None:
        """A runtime holding the real watchdog code; only supervisor.py is the stand-in."""
        orchestrator = runtime / ".orchestrator"
        orchestrator.mkdir(parents=True, exist_ok=True)
        (runtime / "scripts").mkdir(exist_ok=True)
        repo = rollout.ORCHESTRATOR_DIR.parent
        for module in list(sys.modules.values()):
            module_file = getattr(module, "__file__", None)
            if module_file and Path(module_file).parent == rollout.ORCHESTRATOR_DIR and not Path(module_file).name.startswith("test_"):
                shutil.copy2(module_file, orchestrator)
        shutil.copy2(rollout.ORCHESTRATOR_DIR / "config.schema.json", orchestrator)
        shutil.copy2(repo / "scripts" / "run-supervisor-watchdog.sh", runtime / "scripts")
        (orchestrator / "supervisor.py").write_text(FAKE_SUPERVISOR)
        (orchestrator / "fake-supervisor.json").write_text(json.dumps({"sha": sha, **behaviour}))

    def spawn_supervisor(self, runtime: Path) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-u", ".orchestrator/supervisor.py"],
            cwd=runtime,
            env=rollout.watchdog_env(self.status_root, self.config_file),
        )
        self.spawned.append(process)
        deadline = time.monotonic() + PATIENCE_SECONDS
        while time.monotonic() < deadline:
            state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
            if state.get("supervisor", {}).get("pid") == process.pid:
                self.assertEqual(rollout.common.iter_supervisor_pids(runtime), [process.pid])
                return process
            time.sleep(0.02)
        self.fail("stand-in supervisor did not start")

    def stop_everything(self) -> None:
        for runtime in (self.previous, self.target, self.other):
            for pid in rollout.common.iter_supervisor_pids(runtime):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        for process in self.spawned:
            process.kill()
            process.wait()

    def write_attempts(self, *ages_seconds: int, **fields: object) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        attempts = [
            {"at": rollout.supervisor_watchdog.isoformat_utc(now - timedelta(seconds=age)), "reason": "pid_not_alive"}
            for age in ages_seconds
        ]
        self.watchdog_state.write_text(json.dumps({"restart_attempts": attempts, **fields}) + "\n")

    def charged(self) -> list[int]:
        """The starts the shared restart budget counts."""
        if not self.watchdog_state.exists():
            return []
        return [attempt["new_pid"] for attempt in json.loads(self.watchdog_state.read_text())["restart_attempts"]]

    def safe_mode(self) -> object:
        return json.loads(self.state_file.read_text()).get("watchdog", {}).get("safe_mode_until")

    def roll_out(self, *extra: str) -> int:
        with contextlib.redirect_stdout(self.stdout):
            return rollout.main([*rollout_args(self.source, self.parent, self.link, self.status_root), *extra])

    def assert_untouched(self, old: subprocess.Popen | None, config: str, watchdog_state: str | None) -> None:
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")
        self.assertEqual(self.config_file.read_text(), config)
        self.assertEqual(self.watchdog_state.read_text() if self.watchdog_state.exists() else None, watchdog_state)
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        if old is not None:
            self.assertIsNone(old.poll())
            self.assertEqual(self.pid_file.read_text().strip(), str(old.pid))


class WatchdogRolloutTests(WatchdogRolloutHarness):
    def test_legitimate_restart_is_proven_on_the_selected_runtime(self) -> None:
        old = self.spawn_supervisor(self.previous)
        real_run = subprocess.run
        commands: list[list[str]] = []

        def recording_run(args: list[str], **kwargs: object) -> object:
            commands.append(args)
            return real_run(args, **kwargs)

        with mock.patch.object(rollout.subprocess, "run", recording_run):
            self.assertEqual(self.roll_out(), 0)

        self.assertEqual(self.link.resolve(), self.target)
        self.assertIn(str(self.link / "scripts" / "ai_status.py"), self.launcher.read_text())
        self.assertIn("PANTHEON_STATUS_ROOT", self.launcher.read_text())
        self.assertNotIn("ORCH_CONFIG_PATH=", self.launcher.read_text())
        self.assertTrue(os.access(self.launcher, os.X_OK))
        self.assertIsNotNone(old.wait(timeout=5))
        running = rollout.common.iter_supervisor_pids(self.target)
        self.assertEqual(len(running), 1)
        self.assertEqual(rollout.common.iter_supervisor_pids(self.previous), [])
        self.assertEqual(json.loads(self.state_file.read_text())["supervisor"]["pid"], running[0])
        self.assertIn(f"supervisor_proven pid={running[0]} runtime={self.target}", self.stdout.getvalue())
        self.assertIn("rollout complete", self.stdout.getvalue())
        self.assertEqual(
            commands,
            [
                [
                    "bash",
                    str(self.target / "scripts" / "run-supervisor-watchdog.sh"),
                    "--config",
                    str(self.config_file),
                    "--restart",
                    "--json",
                ]
            ],
        )
        attempts = json.loads(self.watchdog_state.read_text())["restart_attempts"]
        self.assertEqual([attempt["new_pid"] for attempt in attempts], running)

    def test_reloading_the_selected_runtime_replaces_its_supervisor(self) -> None:
        self.link.unlink()
        self.link.symlink_to(self.target)
        old = self.spawn_supervisor(self.target)

        self.assertEqual(self.roll_out(), 0)

        self.assertIsNotNone(old.wait(timeout=5))
        running = rollout.common.iter_supervisor_pids(self.target)
        self.assertEqual(len(running), 1)
        self.assertNotEqual(running, [old.pid])

    def test_exit_zero_suppression_after_the_stop_is_not_recovery(self) -> None:
        """The 2026-11-06T11:30Z failure: exit 0, suppress_restart, no pid."""
        self.spawn_supervisor(self.previous)
        real_terminate = rollout.common.terminate_supervisor_processes

        def budget_spent_while_stopping(*args: object, **kwargs: object) -> dict[int, bool]:
            stopped = real_terminate(*args, **kwargs)
            self.write_attempts(120, 60, 30)
            return stopped

        with mock.patch.object(rollout.common, "terminate_supervisor_processes", budget_spent_while_stopping):
            with self.assertRaises(SystemExit) as caught:
                self.roll_out()

        message = str(caught.exception)
        self.assertIn("decision=suppress_restart reason=restart_budget_window_exhausted new_pid=None", message)
        self.assertIn("restored previous runtime and status launcher", message)
        self.assertIn("previous supervisor NOT verified", message)
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")
        self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
        self.assertEqual(len(json.loads(self.watchdog_state.read_text())["restart_attempts"]), 3)

    def test_inadmissible_restart_refuses_before_touching_the_healthy_service(self) -> None:
        old = self.spawn_supervisor(self.previous)
        future = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        spent_hour = (3000, 2800, 2600, 2400, 2200, 2000)
        cases: list[tuple[str, dict[str, object], object]] = [
            ("restart_budget_window_exhausted", {}, (120, 60, 30)),
            ("restart_budget_hour_exhausted", {}, spent_hour),
            ("watchdog_circuit_open", {}, {"open": True, "until": future}),
            ("restart_backoff_active", {"backoff_schedule_seconds": [600]}, (60,)),
            ("watchdog_disabled", {"enabled": False}, ()),
            ("resource_pressure:active_worker_count_above_threshold", {"max_active_workers": -1}, ()),
            ("unusable_state", {}, "not json"),
            ("unusable_state", {}, "[]\n"),
            ("unusable_state", {}, '{"restart_attempts": 3}\n'),
            ("unusable_state", {}, '{"circuit": []}\n'),
        ]
        for expected, watchdog, state in cases:
            with self.subTest(expected=expected, state=state):
                self.write_config(**watchdog)
                if isinstance(state, tuple):
                    self.write_attempts(*state)
                elif isinstance(state, dict):
                    self.write_attempts(circuit=state)
                else:
                    self.watchdog_state.write_text(state)
                config, recorded = self.config_file.read_text(), self.watchdog_state.read_text()

                with mock.patch.object(rollout.subprocess, "run") as run, \
                     mock.patch.object(rollout.common.time, "sleep"), \
                     mock.patch.object(rollout.common, "terminate_supervisor_processes") as terminate, \
                     mock.patch.object(rollout, "add_runtime_worktree") as prepare:
                    with self.assertRaisesRegex(SystemExit, f"restart_not_admissible: {expected}"):
                        self.roll_out()

                run.assert_not_called()
                terminate.assert_not_called()
                prepare.assert_not_called()
                self.assert_untouched(old, config, recorded)

    def test_budget_preflight_uses_only_started_attempts_without_writing_state(self) -> None:
        self.write_config(backoff_schedule_seconds=[30])
        context = rollout.load_watchdog_context(
            rollout.SelectionClaim(self.link), self.target, self.status_root, self.config_file, self.pid_file,
        )
        now = datetime.now(UTC).replace(microsecond=0)
        at = rollout.supervisor_watchdog.isoformat_utc(now - timedelta(seconds=10))
        for recorded, expected in (
            ({"new_pid": None}, None),
            ({"new_pid": 123}, "restart_backoff_active"),
            ({}, "restart_backoff_active"),  # Older watchdogs did not record new_pid.
        ):
            with self.subTest(recorded=recorded):
                self.watchdog_state.write_text(json.dumps({"restart_attempts": [{"at": at, **recorded}]}))
                before = self.watchdog_state.read_bytes()
                self.assertEqual(rollout.budget_refusal(context, now), expected)
                self.assertEqual(self.watchdog_state.read_bytes(), before)

    def test_relative_budget_state_is_read_where_the_target_watchdog_keeps_it(self) -> None:
        old = self.spawn_supervisor(self.previous)
        self.write_config(state_file=".orchestrator/watchdog-state.json")
        config = self.config_file.read_text()
        self.write_attempts(120, 60, 30)
        (self.target / ".orchestrator" / "watchdog-state.json").write_text(self.watchdog_state.read_text())
        self.watchdog_state.unlink()

        with self.assertRaisesRegex(SystemExit, "restart_budget_window_exhausted"):
            self.roll_out()

        self.assert_untouched(old, config, None)

    def test_suppression_held_only_under_the_previous_runtime_refuses(self) -> None:
        """A relative state file stays behind on the switch; its suppression still applies."""
        old = self.spawn_supervisor(self.previous)
        held = self.previous / ".orchestrator" / "watchdog-state.json"
        future = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        spent_hour = (3000, 2800, 2600, 2400, 2200, 2000)
        cases: list[tuple[str, dict[str, object], object]] = [
            ("restart_budget_window_exhausted", {}, (120, 60, 30)),
            ("restart_budget_hour_exhausted", {}, spent_hour),
            ("watchdog_circuit_open", {}, {"open": True, "until": future}),
            ("restart_backoff_active", {"backoff_schedule_seconds": [600]}, (60,)),
            ("unusable_state", {}, "[]\n"),
        ]
        for expected, watchdog, state in cases:
            with self.subTest(expected=expected):
                self.write_config(state_file=".orchestrator/watchdog-state.json", **watchdog)
                config = self.config_file.read_text()
                if isinstance(state, tuple):
                    self.write_attempts(*state)
                elif isinstance(state, dict):
                    self.write_attempts(circuit=state)
                else:
                    self.watchdog_state.write_text(state)
                self.watchdog_state.replace(held)
                recorded = held.read_text()

                with mock.patch.object(rollout.common, "terminate_supervisor_processes") as terminate:
                    with self.assertRaisesRegex(SystemExit, f"restart_not_admissible: {expected}"):
                        self.roll_out()

                terminate.assert_not_called()
                self.assert_untouched(old, config, None)
                self.assertEqual(held.read_text(), recorded)
                self.assertFalse((self.target / ".orchestrator" / "watchdog-state.json").exists())

    def test_relative_budget_is_neither_migrated_nor_reset_by_a_legitimate_restart(self) -> None:
        self.spawn_supervisor(self.previous)
        self.write_config(state_file=".orchestrator/watchdog-state.json")
        held = self.previous / ".orchestrator" / "watchdog-state.json"
        self.write_attempts(2000)
        self.watchdog_state.replace(held)
        recorded = held.read_text()

        self.assertEqual(self.roll_out(), 0)

        self.assertEqual(held.read_text(), recorded)
        target_state = json.loads((self.target / ".orchestrator" / "watchdog-state.json").read_text())
        running = rollout.common.iter_supervisor_pids(self.target)
        self.assertEqual([attempt["new_pid"] for attempt in target_state["restart_attempts"]], running)

    def fake_full_disks(self, *full: Path) -> object:
        """Only the operator's in-process view; the target's real watchdog measures for real."""
        real_statvfs = os.statvfs

        def statvfs(path: object) -> object:
            if Path(str(path)) in full:
                return SimpleNamespace(f_bavail=0, f_frsize=4096, f_blocks=1000)
            return real_statvfs(path)

        return mock.patch.object(rollout.supervisor_watchdog.os, "statvfs", statvfs)

    def test_full_runtime_parent_refuses_although_the_operator_checkout_has_room(self) -> None:
        old = self.spawn_supervisor(self.previous)
        self.write_config(min_disk_free_gb=0.01)
        config = self.config_file.read_text()
        shutil.rmtree(self.target)
        operator_root = rollout.supervisor_watchdog.ROOT

        with self.fake_full_disks(self.parent), \
             mock.patch.object(rollout, "add_runtime_worktree") as prepare, \
             mock.patch.object(rollout.common, "terminate_supervisor_processes") as terminate:
            with self.assertRaisesRegex(SystemExit, "restart_not_admissible: resource_pressure:disk_free_below_threshold"):
                self.roll_out()

        prepare.assert_not_called()
        terminate.assert_not_called()
        self.assert_untouched(old, config, None)
        self.assertEqual(rollout.supervisor_watchdog.ROOT, operator_root)

    def test_target_filled_by_preparing_it_refuses_before_the_switch(self) -> None:
        old = self.spawn_supervisor(self.previous)
        self.write_config(min_disk_free_gb=0.01)
        config = self.config_file.read_text()
        self.target.rename(self.root / "prepared")

        def prepare(_source: Path, target: Path, _branch: str, _sha: str, **_kwargs: object) -> None:
            (self.root / "prepared").rename(target)

        with self.fake_full_disks(self.target), \
             mock.patch.object(rollout, "add_runtime_worktree", prepare), \
             mock.patch.object(rollout.common, "terminate_supervisor_processes") as terminate:
            with self.assertRaisesRegex(SystemExit, "restart_not_admissible: resource_pressure:disk_free_below_threshold"):
                self.roll_out()

        terminate.assert_not_called()
        self.assert_untouched(old, config, None)

    def test_full_operator_checkout_does_not_refuse_a_target_with_room(self) -> None:
        self.spawn_supervisor(self.previous)
        self.write_config(min_disk_free_gb=0.01)

        with self.fake_full_disks(rollout.supervisor_watchdog.ROOT):
            self.assertEqual(self.roll_out(), 0)

        self.assertEqual(self.link.resolve(), self.target)
        self.assertEqual(len(rollout.common.iter_supervisor_pids(self.target)), 1)

    def test_unusable_config_refuses_with_the_service_running(self) -> None:
        old = self.spawn_supervisor(self.previous)
        for document in ('{"not_a_key": 1}\n', "{broken\n", "{}\n"):
            with self.subTest(document=document):
                self.config_file.write_text(document)
                with mock.patch.object(rollout.common, "terminate_supervisor_processes") as terminate:
                    with self.assertRaisesRegex(SystemExit, "unusable_config"):
                        self.roll_out()
                terminate.assert_not_called()
                self.assert_untouched(old, document, None)

    def test_unverified_identity_refuses(self) -> None:
        # The lock is held, but not by a supervisor of the runtime the link selects.
        old = self.spawn_supervisor(self.other)
        config = self.config_file.read_text()
        with self.assertRaisesRegex(SystemExit, "unverified_supervisor_identity"):
            self.roll_out()
        self.assert_untouched(old, config, None)
        self.stop_everything()

        # A live supervisor whose pid file is gone gives no pid to verify.
        old = self.spawn_supervisor(self.previous)
        self.pid_file.unlink()
        with self.assertRaisesRegex(SystemExit, "unverified_supervisor_identity"):
            self.roll_out()
        self.assertIsNone(old.poll())
        self.assertEqual(self.link.resolve(), self.previous)

    def test_recycled_pid_file_is_never_signalled(self) -> None:
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.spawned.append(bystander)
        self.pid_file.write_text(f"{bystander.pid}\n")

        self.assertEqual(self.roll_out(), 0)

        self.assertIsNone(bystander.poll())
        self.assertEqual(len(rollout.common.iter_supervisor_pids(self.target)), 1)

    def test_wrong_results_roll_back_and_recover_the_previous_supervisor(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "wrong_code": ({"sha": "2" * 40}, "loaded code"),
            "not_looping": ({"lifecycle": "stopping"}, "has not completed a loop"),
            "died": ({"exit_at_once": True}, "exited"),
        }
        for name, (behaviour, expected) in cases.items():
            with self.subTest(name):
                self.install_runtime(self.target, **behaviour)
                self.write_attempts()
                self.launcher.chmod(0o744)
                self.spawn_supervisor(self.previous)

                with mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS", 5.0):
                    with self.assertRaises(SystemExit) as caught:
                        self.roll_out()

                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertIn("restored previous runtime and status launcher; previous supervisor verified", message)
                self.assertNotIn("rollout complete", self.stdout.getvalue())
                self.assertEqual(self.link.resolve(), self.previous)
                self.assertEqual(self.launcher.read_text(), "old writer\n")
                self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
                self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o744)
                recovered = rollout.common.iter_supervisor_pids(self.previous)
                self.assertEqual(len(recovered), 1)
                # The failed start and the recovery both count against the restart budget.
                self.assertEqual([pid in recovered for pid in self.charged()], [False, True])
                self.stop_everything()

    def test_wrong_config_digest_is_not_proof(self) -> None:
        self.spawn_supervisor(self.previous)
        with mock.patch.object(rollout, "config_digest", return_value="0" * 16), \
             mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS", 5.0):
            with self.assertRaises(SystemExit) as caught:
                self.roll_out()
        self.assertIn("loaded config", str(caught.exception))
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        self.assertEqual(self.link.resolve(), self.previous)

    def test_bad_watchdog_output_is_a_failure_despite_exit_status(self) -> None:
        cases = {
            "echo not json": "malformed watchdog result",
            "echo '[]'": "malformed watchdog result",
            "echo '{}'": "malformed watchdog result",
            'echo \'{"decision": "observe_only", "reason": "supervisor_healthy"}\'': "malformed watchdog result",
            'echo \'{"decision": "restart_supervisor", "reason": "x", "new_pid": true}\'': "new_pid=True",
            'echo \'{"decision": "observe_only", "reason": "watchdog_disabled", "new_pid": null}\'': "reason=watchdog_disabled",
            "exit 3": "watchdog exited 3",
        }
        script = self.target / "scripts" / "run-supervisor-watchdog.sh"
        for body, expected in cases.items():
            with self.subTest(body):
                script.write_text(f"#!/usr/bin/env bash\n{body}\n")
                self.write_attempts()
                self.spawn_supervisor(self.previous)

                with self.assertRaises(SystemExit) as caught:
                    self.roll_out()

                self.assertIn(expected, str(caught.exception))
                self.assertIn("previous supervisor verified", str(caught.exception))
                self.assertEqual(self.link.resolve(), self.previous)
                self.assertEqual(self.launcher.read_text(), "old writer\n")
                self.assertEqual(len(rollout.common.iter_supervisor_pids(self.previous)), 1)
                self.assertNotIn("rollout complete", self.stdout.getvalue())
                self.stop_everything()

    def test_exception_after_the_switch_takes_the_rollback_path(self) -> None:
        real_terminate = rollout.common.terminate_supervisor_processes
        real_proof = rollout.loaded_runtime_failure

        def stop_raises(root: Path, **kwargs: object) -> dict[int, bool]:
            if root == self.previous:
                raise OSError("stop broke")
            return real_terminate(root, **kwargs)

        def proof_raises(context: object, runtime: Path, *args: object) -> str | None:
            if runtime == self.target:
                raise ValueError("proof broke")
            return real_proof(context, runtime, *args)

        # Stopping happens before anything is published; proof after the start.
        cases = {
            "switch raised OSError: stop broke": (
                "terminate_supervisor_processes", rollout.common, stop_raises,
                "previous runtime and status launcher kept; previous supervisor verified",
            ),
            "restart raised ValueError: proof broke": (
                "loaded_runtime_failure", rollout, proof_raises,
                "restored previous runtime and status launcher; previous supervisor verified",
            ),
        }
        for expected, (name, owner, replacement, recovered) in cases.items():
            with self.subTest(expected):
                self.write_attempts()
                self.spawn_supervisor(self.previous)

                with mock.patch.object(owner, name, replacement), self.assertRaises(SystemExit) as caught:
                    self.roll_out()

                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertIn(recovered, message)
                self.assertNotIn("rollout complete", self.stdout.getvalue())
                self.assertEqual(self.link.resolve(), self.previous)
                self.assertEqual(self.launcher.read_text(), "old writer\n")
                self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
                self.assertEqual(len(rollout.common.iter_supervisor_pids(self.previous)), 1)
                self.stop_everything()

    def test_exception_during_recovery_is_reported_with_the_selection_restored(self) -> None:
        self.spawn_supervisor(self.previous)
        real_prove = rollout.run_watchdog_and_prove

        def recovery_raises(context: object, runtime: Path, code_sha: str) -> str | None:
            if runtime == self.previous:
                raise ValueError("recovery broke")
            return real_prove(context, runtime, code_sha)

        (self.target / "scripts" / "run-supervisor-watchdog.sh").write_text("#!/usr/bin/env bash\nexit 3\n")
        with mock.patch.object(rollout, "run_watchdog_and_prove", recovery_raises), self.assertRaises(SystemExit) as caught:
            self.roll_out()

        message = str(caught.exception)
        self.assertIn("watchdog exited 3", message)
        self.assertIn("previous supervisor NOT verified: ValueError: recovery broke", message)
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")

    def test_supervisor_that_will_not_stop_is_not_joined_by_a_second(self) -> None:
        old = self.spawn_supervisor(self.previous)
        real_terminate = rollout.common.terminate_supervisor_processes

        def refuses_to_stop(root: Path, **kwargs: object) -> dict[int, bool]:
            return {old.pid: False} if root == self.previous else real_terminate(root, **kwargs)

        with mock.patch.object(rollout.common, "terminate_supervisor_processes", refuses_to_stop):
            with self.assertRaises(SystemExit) as caught:
                self.roll_out()

        self.assertIn(f"did not stop: [{old.pid}]", str(caught.exception))
        self.assertIn("previous supervisor verified", str(caught.exception))
        self.assertIsNone(old.poll())
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
        self.assertEqual(self.charged(), [])

    def test_budget_spent_while_preparing_refuses_before_the_switch(self) -> None:
        old = self.spawn_supervisor(self.previous)
        self.target.rename(self.root / "prepared")

        def prepare_while_cron_acts(_source: Path, target: Path, _branch: str, _sha: str, **_kwargs: object) -> None:
            (self.root / "prepared").rename(target)
            self.write_attempts(120, 60, 30)

        config = self.config_file.read_text()
        with mock.patch.object(rollout, "add_runtime_worktree", prepare_while_cron_acts):
            with self.assertRaisesRegex(SystemExit, "restart_budget_window_exhausted"):
                self.roll_out()

        self.assert_untouched(old, config, self.watchdog_state.read_text())

    def test_dry_run_reports_admission_and_changes_nothing(self) -> None:
        old = self.spawn_supervisor(self.previous)
        config = self.config_file.read_text()

        self.assertEqual(self.roll_out("--dry-run"), 0)
        self.assertIn("restart_admission=admissible", self.stdout.getvalue())
        self.assert_untouched(old, config, None)

        self.write_attempts(120, 60, 30)
        with self.assertRaisesRegex(SystemExit, "restart_budget_window_exhausted"):
            self.roll_out("--dry-run")
        self.assert_untouched(old, config, self.watchdog_state.read_text())

    def test_protected_refusal_still_comes_first(self) -> None:
        old = self.spawn_supervisor(self.previous)
        config = self.config_file.read_text()
        (self.status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "A", "protected_paths": ["guarded/zone"]}]}), encoding="utf-8"
        )
        with mock.patch.object(rollout, "protected_preflight", side_effect=SystemExit("refusing rollout: drift")), \
             mock.patch.object(rollout, "restart_refusal") as admission:
            with self.assertRaisesRegex(SystemExit, "refusing rollout: drift"):
                self.roll_out()
        admission.assert_not_called()
        self.assert_untouched(old, config, None)

    def test_reused_target_holding_a_protected_body_refuses_before_the_switch(self) -> None:
        old = self.spawn_supervisor(self.previous)
        config = self.config_file.read_text()
        with mock.patch.object(rollout, "clean", lambda repo, **_kwargs: repo != self.target):
            with self.assertRaisesRegex(SystemExit, "existing target is not the expected clean runtime"):
                self.roll_out()
        self.assert_untouched(old, config, None)

    def test_proof_accepts_what_the_real_supervisor_stamps(self) -> None:
        """The proof reads the fields the stand-in writes; hold both to the real writer."""
        import supervisor

        claim = rollout.SelectionClaim(self.link)
        context = rollout.load_watchdog_context(claim, self.target, self.status_root, self.config_file, self.pid_file)
        pid = os.getpid()
        now = rollout.common.utc_now()
        state: dict[str, object] = {}
        with mock.patch.dict(os.environ, {rollout.common.CONFIG_PATH_ENV_VAR: str(self.config_file)}), \
             mock.patch.object(supervisor, "_TREE_PROVENANCE_CACHE", None), \
             mock.patch.object(supervisor, "_LOADED_PROVENANCE", None):
            supervisor.stamp_supervisor_runtime_state(
                context.config, state, planning_state=None, heartbeat_at=now, lifecycle="starting"
            )
            first_heartbeat = json.loads(json.dumps(state))
            supervisor.stamp_supervisor_runtime_state(
                context.config,
                state,
                planning_state=None,
                heartbeat_at=now,
                lifecycle="running",
                loop_started_at=now,
                loop_finished_at=now,
                loop_error=None,
            )
        code_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=rollout.common.ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        digest = rollout.config_digest(self.config_file)

        def failure_for(document: object) -> str | None:
            self.state_file.write_text(json.dumps(document))
            return rollout.loaded_runtime_failure(context, self.target, code_sha, digest, pid)

        with mock.patch.object(rollout.common, "iter_supervisor_pids", return_value=[pid]), \
             mock.patch.object(rollout.supervisor_watchdog, "supervisor_lock_held", return_value=True):
            self.assertIn("has not completed a loop", failure_for(first_heartbeat))
            self.assertIsNone(failure_for(state))
            self.assertIn("loaded code", rollout.loaded_runtime_failure(context, self.target, "2" * 40, digest, pid))
            self.assertIn("loaded config", rollout.loaded_runtime_failure(context, self.target, code_sha, "0" * 16, pid))
        with mock.patch.object(rollout.common, "iter_supervisor_pids", return_value=[pid + 1]), \
             mock.patch.object(rollout.supervisor_watchdog, "supervisor_lock_held", return_value=True):
            self.assertIn("heartbeat", rollout.loaded_runtime_failure(context, self.target, code_sha, digest, pid + 1))


def human_card(**fields: object) -> dict[str, object]:
    return {"id": "CARD-1", "status": "in_progress", "owner": "Claude", "reviewer": "Codex", **fields}


# Started as the installed status command; the transaction is the one every status command uses.
STATUS_WRITER = """\
import json, sys

sys.path.insert(0, {scripts!r})
import ai_status


def pause(stage):
    if sys.argv[1] == stage:
        print(stage, flush=True)
        sys.stdin.readline()


pause("before")
with ai_status.status_write_transaction():
    pause("inside")
    board = json.loads(ai_status.STATUS_FILE.read_text())
    board.update(json.loads(sys.argv[2]))
    ai_status.STATUS_FILE.write_text(json.dumps(board))
"""


class HumanRecordPreflightTests(WatchdogRolloutHarness):
    """Older Human/Ops records are settled by the version that wrote them, not reinterpreted."""

    REFUSED = {
        "owner in review_approved": (human_card(status="review_approved", owner="Human/Ops"), []),
        "reviewer in review": (human_card(status="review", reviewer="Human/Ops"), []),
        "issued approval": (
            human_card(status="blocked", human_continuation_approval={"status": "issued"}), [],
        ),
        "malformed approval": (human_card(status="blocked", human_continuation_approval="issued"), []),
        "pending handoff": (
            human_card(status="blocked"), [{"task_id": "CARD-1", "to": "Human/Ops", "status": "pending"}],
        ),
        # `assign` replaced the reviewer but kept the handoff: its merge_group recovery is still open.
        "handoff kept by an open recovery": (human_card(status="review"), [{
            "task_id": "CARD-1", "to": "Human/Ops", "status": "superseded", "reason": "merge_group_failure",
            "superseded_by_assignment": {
                "role": "reviewer", "replaced_by": "Codex", "by": "Orchestrator", "source": "merge_group_failure",
            },
        }]),
    }
    ADMITTED = {
        "ordinary review": (human_card(status="review"), []),
        "human owner outside review": (human_card(status="blocked", owner="Human/Ops"), []),
        "consumed approval": (human_card(
            human_continuation_approval={"status": "consumed"},
            human_continuation_approval_history=[{"status": "consumed"}],
        ), []),
        "settled handoffs": (human_card(), [
            {"task_id": "CARD-1", "to": "Human/Ops", "status": "done"},
            {"task_id": "CARD-1", "to": "Human/Ops", "status": "superseded", "superseded_by_branch": "task/CARD-1"},
            {"task_id": "CARD-1", "to": "Codex", "status": "pending"},
        ]),
        "finished card": (
            human_card(status="done", reviewer="Human/Ops"),
            [{"task_id": "CARD-1", "to": "Human/Ops", "status": "pending"}],
        ),
    }

    def write_board(self, card: dict[str, object], handoffs: list[dict[str, object]]) -> bytes:
        self.board = self.status_root / "ai-status.json"
        self.board.write_text(json.dumps({"tasks": [card], "handoffs": handoffs}))
        return self.board.read_bytes()

    def test_unsettled_human_records_refuse_and_name_the_card(self) -> None:
        old = self.spawn_supervisor(self.previous)
        for label, (card, handoffs) in self.REFUSED.items():
            for extra in ((), ("--dry-run",)):
                with self.subTest(label, extra=extra):
                    before = self.write_board(card, handoffs)
                    with self.assertRaisesRegex(SystemExit, "refusing rollout: unsettled Human/Ops records.*CARD-1"):
                        self.roll_out(*extra)
                    self.assertEqual(self.board.read_bytes(), before)
                    self.assert_untouched(old, self.config_file.read_text(), None)

    def test_settled_boards_pass_without_being_written(self) -> None:
        for label, (card, handoffs) in self.ADMITTED.items():
            with self.subTest(label):
                before = self.write_board(card, handoffs)
                self.assertEqual(self.roll_out("--dry-run"), 0)
                self.assertIn("human_records=settled", self.stdout.getvalue())
                self.assertEqual(self.board.read_bytes(), before)

    def test_unreadable_board_refuses(self) -> None:
        self.write_board(human_card(), [])
        for text in ('{"tasks": ["CARD-1"]}', '[]'):
            with self.subTest(text):
                self.board.write_text(text)
                with self.assertRaisesRegex(RuntimeError, "Human/Ops record check cannot run"):
                    rollout.require_settled_human_records(self.status_root)

    def test_record_written_before_the_old_version_stopped_keeps_it_selected(self) -> None:
        self.write_board(human_card(), [])
        real_stop = rollout.stop_supervisors

        def stop_after_late_write(runtime: Path, confirm: Callable[[], None]) -> str | None:
            failure = real_stop(runtime, confirm)
            self.write_board(*self.REFUSED["pending handoff"])
            return failure

        self.spawn_supervisor(self.previous)
        with mock.patch.object(rollout, "stop_supervisors", stop_after_late_write), \
             self.assertRaises(SystemExit) as caught:
            self.roll_out()

        self.assertIn("CARD-1: unsettled handoff to Human/Ops", str(caught.exception))
        self.assertIn("previous supervisor verified", str(caught.exception))
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")

    def start_status_writer(self, stage: str, change: dict[str, object], *, old_version: bool) -> subprocess.Popen[str]:
        """A status command as its own process, paused before or inside the real write transaction."""
        script = (self.previous if old_version else self.other) / "scripts" / "ai_status.py"
        script.write_text(STATUS_WRITER.format(scripts=str(rollout.ORCHESTRATOR_DIR.parent / "scripts")))
        self.launcher.write_bytes(rollout.status_launcher(self.link))
        # The old version is reached as installed; any other code root only shares the board and its lock.
        command = ["bash", str(self.launcher)] if old_version else [sys.executable, str(script)]
        writer = subprocess.Popen(
            [*command, stage, json.dumps(change)],
            env=rollout.watchdog_env(self.status_root, self.config_file),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

        def reap() -> None:
            writer.kill()
            writer.communicate()

        self.addCleanup(reap)
        self.assertEqual(writer.stdout.readline(), stage + "\n")
        return writer

    def status_lock_is_free(self) -> bool:
        with (self.status_root / "ai-status.json.lock").open("a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def test_status_write_already_under_way_is_judged_before_publication(self) -> None:
        """It commits only once the rollout waits for it, or at the latest as the new version is published."""
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)
        approval, handoffs = self.REFUSED["issued approval"]
        late = {"refused": {"tasks": [approval], "handoffs": handoffs}, "admitted": {"tasks": [human_card(next="late")]}}
        real_replace, real_retire = rollout.replace_file, rollout.retire_runtime_link
        for (stage, old_version), (outcome, change) in itertools.product(
            (("inside", True), ("inside", False), ("before", True)), late.items(),
        ):
            with self.subTest(stage=stage, old_version=old_version, outcome=outcome):
                if self.link.resolve() != self.previous:
                    rollout.common.terminate_supervisor_processes(self.target)
                    replace_link(self.link, self.previous)
                self.write_board(human_card(), [])
                if not rollout.common.iter_supervisor_pids(self.previous):
                    self.spawn_supervisor(self.previous)
                writer = self.start_status_writer(stage, change, old_version=old_version)
                launcher = self.launcher.read_bytes()
                committed_while: list[str] = []
                retiring: list[Path] = []

                def commit(during: str, *, writer=writer, committed_while=committed_while) -> None:
                    if not committed_while:
                        committed_while.append(during)
                        writer.stdin.write("\n")
                        writer.stdin.flush()

                def wait(seconds: float, *, commit=commit, retiring=retiring) -> None:
                    # Not while it still stops the old supervisor: too early to prove anything.
                    if retiring:
                        commit("waiting")
                    time.sleep(seconds)

                def retire(link: Path, runtime: Path, *, retiring=retiring) -> None:
                    retiring.append(runtime)
                    real_retire(link, runtime)

                def publish(path: Path, content: bytes, mode: int, *, commit=commit, writer=writer) -> None:
                    commit("publishing")
                    writer.wait(timeout=PATIENCE_SECONDS)
                    real_replace(path, content, mode)

                clock = SimpleNamespace(monotonic=time.monotonic, sleep=wait)
                with mock.patch.object(rollout, "time", clock), \
                     mock.patch.object(rollout, "retire_runtime_link", retire), \
                     mock.patch.object(rollout, "replace_file", publish):
                    try:
                        result: object = self.roll_out()
                    except SystemExit as refusal:
                        result = str(refusal)

                self.assertEqual(writer.wait(timeout=PATIENCE_SECONDS), 0)
                self.assertEqual(json.loads(self.board.read_text())["tasks"], change["tasks"])
                if outcome == "refused":
                    self.assertIn("CARD-1: unconsumed continuation approval", str(result))
                    self.assertIn("previous supervisor verified", str(result))
                    self.assertEqual(self.link.resolve(), self.previous)
                    self.assertEqual(self.launcher.read_bytes(), launcher)
                else:
                    self.assertEqual(result, 0)
                    self.assertEqual(self.link.resolve(), self.target)
                self.assertEqual(committed_while, ["waiting"])
                self.assertTrue(self.status_lock_is_free())

    def test_status_transaction_that_never_ends_keeps_the_selection(self) -> None:
        change = {"tasks": [human_card(next="late")]}
        self.write_board(human_card(), [])
        writer = self.start_status_writer("inside", change, old_version=False)
        # A preflight neither waits for the transaction nor writes anything.
        self.assertEqual(self.roll_out("--dry-run"), 0)

        self.spawn_supervisor(self.previous)
        with mock.patch.object(rollout, "SWITCH_LOCK_TIMEOUT_SECONDS", 5.0), self.assertRaisesRegex(
            SystemExit, "status transaction still open.*previous supervisor verified",
        ):
            self.roll_out()
        self.assertEqual(self.link.resolve(), self.previous)

        def fail_with_the_lock_held(*_args: object) -> str:
            return "injected failure after publication"

        # The same holder arriving after publication: the rollback says that it was not done.
        real_gate = rollout.status_write_gate
        gates: list[Path] = []

        @contextlib.contextmanager
        def gate_free_for_the_switch(status_root: Path):
            gates.append(status_root)
            with real_gate(status_root) as shut:
                yield shut if len(gates) > 1 else lambda: None

        with mock.patch.object(rollout, "SWITCH_LOCK_TIMEOUT_SECONDS", 5.0), \
             mock.patch.object(rollout, "status_write_gate", gate_free_for_the_switch), \
             mock.patch.object(rollout, "restart_with_watchdog", fail_with_the_lock_held), \
             self.assertRaisesRegex(SystemExit, "rollback NOT done.*status transaction still open"):
            self.roll_out()
        self.assertEqual(self.link.resolve(), self.target)

        writer.communicate("\n", timeout=PATIENCE_SECONDS)
        self.assertEqual(json.loads(self.board.read_text())["tasks"], change["tasks"])
        self.assertTrue(self.status_lock_is_free())

    def test_preflight_leaves_no_lock_file(self) -> None:
        self.write_board(human_card(), [])
        before = sorted(self.status_root.rglob("*"))
        self.assertEqual(self.roll_out("--dry-run"), 0)
        self.assertEqual(sorted(self.status_root.rglob("*")), before)

    def test_selection_is_restored_under_the_status_lock_and_started_after_it(self) -> None:
        self.write_board(human_card(), [])
        real_restore, real_prove, real_replace = rollout.restore_file, rollout.run_watchdog_and_prove, rollout.replace_file
        for failing in ("publication", "start"):
            with self.subTest(failing=failing):
                if not rollout.common.iter_supervisor_pids(self.previous):
                    self.spawn_supervisor(self.previous)
                free: list[tuple[str, bool]] = []

                def restore(path: Path, snapshot: rollout.FileSnapshot, *, free=free) -> None:
                    free.append(("restore", self.status_lock_is_free()))
                    self.assertEqual(self.link.resolve(), self.previous)
                    real_restore(path, snapshot)

                def prove(
                    context: object, runtime: Path, sha: str, *, free=free,
                ) -> str | None:
                    free.append((runtime.name, self.status_lock_is_free()))
                    failure = real_prove(context, runtime, sha)
                    return "injected start failure" if runtime == self.target else failure

                def publish(path: Path, content: bytes, mode: int, *, free=free, failing=failing) -> None:
                    if failing == "publication" and not free:
                        raise OSError("injected publication failure")
                    real_replace(path, content, mode)

                with mock.patch.object(rollout, "restore_file", restore), \
                     mock.patch.object(rollout, "run_watchdog_and_prove", prove), \
                     mock.patch.object(rollout, "replace_file", publish), \
                     self.assertRaisesRegex(SystemExit, f"injected {failing} failure.*previous supervisor verified"):
                    self.roll_out()
                started = [] if failing == "publication" else [(self.target.name, True)]
                self.assertEqual(free, [*started, ("restore", False), (self.previous.name, True)])
                self.assertEqual(self.link.resolve(), self.previous)
                self.assertEqual(self.launcher.read_text(), "old writer\n")


class SwitchOrderHarness(WatchdogRolloutHarness):
    """Scheduled runs, paused shells and the starts they lead to."""

    def setUp(self) -> None:
        super().setUp()
        self.starts = self.status_root / "starts.txt"
        for runtime in (self.previous, self.target, self.other):
            behaviour_file = runtime / ".orchestrator" / "fake-supervisor.json"
            behaviour = json.loads(behaviour_file.read_text())
            behaviour["starts"] = str(self.starts)
            behaviour_file.write_text(json.dumps(behaviour))

    def started(self) -> list[Path]:
        return [Path(line) for line in self.starts.read_text().splitlines()] if self.starts.exists() else []

    def wait_for(self, path: Path) -> None:
        deadline = time.monotonic() + PATIENCE_SECONDS
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path.name} not reached")
            time.sleep(0.02)

    def fire_watchdog(
        self, *, serves: bool = True, env_extra: dict[str, str] | None = None,
    ) -> dict[str, object]:
        """One scheduled run, exactly as the installed cron entry makes it.

        Without ``serves`` what it starts is held before it can say so.
        """
        env = rollout.watchdog_env(self.status_root, self.config_file)
        if env_extra:
            env.update(env_extra)
        result = subprocess.run(
            ["bash", "scripts/run-supervisor-watchdog.sh", "--config", str(self.config_file), "--restart", "--json"],
            cwd=self.link,
            env=env,
            stdout=subprocess.PIPE,
            text=True,
            check=True,
        )
        decision = json.loads(result.stdout)
        if decision.get("new_pid") and serves:
            deadline = time.monotonic() + PATIENCE_SECONDS
            while decision["new_pid"] != rollout.supervisor_watchdog.read_pid_file(self.pid_file):
                self.assertLess(time.monotonic(), deadline, "watchdog-started supervisor did not start")
                time.sleep(0.02)
        return decision

    def spawn_old_watchdog(self, seconds: float, *, through_link: bool = False) -> subprocess.Popen[bytes]:
        """A scheduled run of the previous runtime that is still busy."""
        script = (self.previous / "scripts" if through_link else self.root / "busy") / "supervisor_watchdog.py"
        script.parent.mkdir(exist_ok=True)
        running = self.root / f"watchdog-running-{len(list(self.root.glob('watchdog-running-*')))}"
        script.write_text(f"import pathlib, time\npathlib.Path({str(running)!r}).touch()\ntime.sleep({seconds})\n")
        # Named by the link alone, it can be recognised only through that path.
        process = (
            subprocess.Popen([sys.executable, str(self.link / "scripts" / script.name)], cwd=self.root)
            if through_link
            else subprocess.Popen([sys.executable, str(script)], cwd=self.previous)
        )

        def reap() -> None:
            process.kill()
            process.wait()

        self.addCleanup(reap)
        deadline = time.monotonic() + 10.0
        # Listed as a process before it has opened its script, it would only fail on a retired link.
        while not running.exists() or process.pid not in rollout.one_shot_pids(self.previous):
            self.assertLess(time.monotonic(), deadline, "old watchdog not recognised")
            time.sleep(0.02)
        self.assertEqual(rollout.one_shot_pids(self.target), [])
        return process

    def cron_command(self) -> str:
        """What cron hands to ``sh -c``, from the entry the installer writes for the stable link."""
        return supervisor_watchdog_install.render_cron_line(self.link).split(maxsplit=5)[5]

    def pause_shell(self, *command: str, cwd: Path | None = None) -> subprocess.Popen[str]:
        """Start a shell that says it is ready and goes on only after a line on its stdin."""
        shell = subprocess.Popen(
            command, cwd=cwd or self.root, env=rollout.watchdog_env(self.status_root, self.config_file),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

        def reap() -> None:
            shell.kill()
            shell.communicate()

        self.addCleanup(reap)
        self.assertEqual(shell.stdout.readline(), "ready\n")
        return shell

    def pause_cron_after_cd(self) -> subprocess.Popen[str]:
        change_directory, launch = self.cron_command().split(" && ", 1)
        return self.pause_shell("sh", "-c", f"{change_directory} && echo ready && read -r _ && {launch}")

    def record_watchdog_starts(self) -> Callable[[], list[Path]]:
        """Have both wrappers note which runtime they start a watchdog of."""
        record = self.status_root / "watchdog-starts.txt"
        for runtime in (self.previous, self.target):
            wrapper = runtime / "scripts" / "run-supervisor-watchdog.sh"
            shebang, body = wrapper.read_text().split("\n", 1)
            wrapper.write_text(f"{shebang}\necho {runtime} >> {record}\n{body}")
        return lambda: [Path(line) for line in record.read_text().splitlines()] if record.exists() else []

    def metric_count(self) -> int:
        metrics = self.orchestrator / "watchdog-metrics.jsonl"
        return len(metrics.read_text().splitlines()) if metrics.exists() else 0


class SwitchOrderRolloutTests(SwitchOrderHarness):
    """The old version and its scheduled watchdog runs are gone before the new one is reachable."""

    def test_running_old_watchdog_exits_before_the_selection_is_published(self) -> None:
        self.spawn_supervisor(self.previous)
        watchdog = self.spawn_old_watchdog(3)
        real_point = rollout.point_link
        exits: list[int | None] = []

        def point(link: Path, target: Path) -> object:
            exits.append(watchdog.poll())
            return real_point(link, target)

        with mock.patch.object(rollout, "point_link", point):
            self.assertEqual(self.roll_out(), 0)
        self.assertEqual(exits, [0])

    def test_old_watchdog_started_after_the_first_check_exits_before_publication(self) -> None:
        """Cron starts it through the link, so only a check made without the link is final."""
        self.spawn_supervisor(self.previous)
        real_wait, real_replace = rollout.wait_for_one_shot_exit, rollout.replace_file
        watchdogs: list[subprocess.Popen[bytes]] = []
        published: list[tuple[int | None, bool]] = []

        def wait_then_cron(runtime: Path, confirm: Callable[[], None]) -> None:
            real_wait(runtime, confirm)
            if not watchdogs:
                watchdogs.append(self.spawn_old_watchdog(2, through_link=True))

        def publish_writer(path: Path, content: bytes, mode: int) -> None:
            """The first of the two published entries; the link follows it."""
            published.append((watchdogs[0].poll(), self.link.is_symlink()))
            real_replace(path, content, mode)

        with mock.patch.object(rollout, "wait_for_one_shot_exit", wait_then_cron), \
             mock.patch.object(rollout, "replace_file", publish_writer):
            self.assertEqual(self.roll_out(), 0)
        # The link was gone as well, so cron could not start one more in between.
        self.assertEqual(published, [(0, False)])
        self.assertEqual(self.link.resolve(), self.target)

    def test_nothing_of_the_old_version_writes_while_the_link_is_retired(self) -> None:
        """The installed status writer and cron entry, before, during and after the switch."""
        writes = self.status_root / "writes.txt"
        metrics = self.orchestrator / "watchdog-metrics.jsonl"
        for runtime in (self.previous, self.target):
            (runtime / "scripts" / "ai_status.py").write_text(
                f"with open({str(writes)!r}, 'a') as handle:\n    handle.write({runtime.name + chr(10)!r})\n"
            )

        def write_status() -> int:
            return subprocess.run(["bash", str(self.launcher)], stderr=subprocess.DEVNULL, check=False).returncode

        def cron() -> int:
            command = (
                f"cd {self.link} && exec bash scripts/run-supervisor-watchdog.sh --config {self.config_file} --restart --json"
            )
            return subprocess.run(
                ["bash", "-c", command], env=rollout.watchdog_env(self.status_root, self.config_file),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            ).returncode

        def recorded() -> tuple[str, str]:
            return tuple(path.read_text() if path.exists() else "" for path in (writes, metrics))

        real_replace = rollout.replace_file
        for outcome, serving in (("fails", self.previous), ("published", self.target)):
            with self.subTest(outcome=outcome):
                self.launcher.write_bytes(rollout.status_launcher(self.link))
                if not rollout.common.iter_supervisor_pids(self.previous):
                    self.spawn_supervisor(self.previous)
                # Both entries do write through the link while it names the old version.
                before = recorded()
                self.assertEqual((write_status(), cron()), (0, 0))
                during = recorded()
                self.assertEqual(during[0], before[0] + self.previous.name + "\n")
                self.assertGreater(len(during[1]), len(before[1]))
                attempts: list[tuple[bool, bool, bool]] = []

                def publish(path: Path, content: bytes, mode: int, *, outcome=outcome, during=during, attempts=attempts) -> None:
                    # A rollback writes the launcher too, but only after the link is back.
                    if not attempts:
                        attempts.append((write_status() != 0, cron() != 0, recorded() == during))
                        if outcome == "fails":
                            raise OSError("injected publication failure")
                    real_replace(path, content, mode)

                with mock.patch.object(rollout, "replace_file", publish):
                    if outcome == "fails":
                        with self.assertRaisesRegex(SystemExit, "injected publication failure.*previous supervisor verified"):
                            self.roll_out()
                    else:
                        self.assertEqual(self.roll_out(), 0)
                self.assertEqual(attempts, [(True, True, True)])

                # Whichever version was kept or selected is the one that writes again.
                self.assertEqual(self.link.resolve(), serving)
                self.assertEqual(write_status(), 0)
                self.assertEqual(writes.read_text(), during[0] + serving.name + "\n")

    def test_old_watchdog_that_never_exits_keeps_the_previous_version(self) -> None:
        self.spawn_supervisor(self.previous)
        watchdog = self.spawn_old_watchdog(600)
        with mock.patch.object(rollout, "WATCHDOG_EXIT_TIMEOUT_SECONDS", 0.5), self.assertRaises(SystemExit) as caught:
            self.roll_out()
        self.assertIn(f"did not exit: [{watchdog.pid}]", str(caught.exception))
        self.assertIn("previous supervisor verified", str(caught.exception))
        self.assertIsNone(watchdog.poll())
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")
        self.assertNotIn(self.target, self.started())

    def test_cron_shell_already_in_the_outgoing_runtime_finishes_before_the_switch(self) -> None:
        """Cron has done its ``cd`` and not yet started the wrapper, forwards and in a rollback."""
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)
        watchdog_starts = self.record_watchdog_starts()
        real_retire, real_restart = rollout.retire_runtime_link, rollout.restart_with_watchdog
        for direction, outgoing, selected in (
            ("switch", self.previous, self.target), ("rollback", self.target, self.previous),
        ):
            with self.subTest(direction):
                if self.link.resolve() != self.previous:
                    rollout.common.terminate_supervisor_processes(self.target)
                    replace_link(self.link, self.previous)
                if not rollout.common.iter_supervisor_pids(self.previous):
                    self.spawn_supervisor(self.previous)
                crons = [self.pause_cron_after_cd()] if direction == "switch" else []
                retiring: list[Path] = []
                released: list[int] = []
                at_publication: list[tuple[int | None, int]] = []

                def restart(*args: object, crons=crons, direction=direction) -> str | None:
                    failure = real_restart(*args)
                    if direction == "rollback":
                        crons.append(self.pause_cron_after_cd())
                        return "injected failure after start"
                    return failure

                def retire(link: Path, runtime: Path, *, retiring=retiring) -> None:
                    retiring.append(runtime)
                    real_retire(link, runtime)

                def wait(
                    seconds: float, *, crons=crons, outgoing=outgoing, retiring=retiring, released=released,
                ) -> None:
                    # The rollout is waiting for this very shell; only now does it go on.
                    if retiring[-1:] == [outgoing] and not released:
                        self.assertIn(crons[0].pid, rollout.one_shot_pids(outgoing, self.link))
                        released.append(crons[0].pid)
                        crons[0].stdin.write("\n")
                        crons[0].stdin.flush()
                    time.sleep(seconds)

                real_point = rollout.point_link

                def point(
                    link: Path, runtime: Path, *, crons=crons, selected=selected, at_publication=at_publication,
                    real_point=real_point, retiring=retiring, outgoing=outgoing,
                ) -> object:
                    if runtime == selected and retiring[-1:] == [outgoing]:
                        at_publication.append((crons[0].poll(), len(watchdog_starts())))
                    return real_point(link, runtime)

                clock = SimpleNamespace(monotonic=time.monotonic, sleep=wait)
                with mock.patch.object(rollout, "time", clock), \
                     mock.patch.object(rollout, "retire_runtime_link", retire), \
                     mock.patch.object(rollout, "point_link", point), \
                     mock.patch.object(rollout, "restart_with_watchdog", restart):
                    if direction == "switch":
                        self.assertEqual(self.roll_out(), 0)
                    else:
                        with self.assertRaisesRegex(SystemExit, "injected failure.*previous supervisor verified"):
                            self.roll_out()

                self.assertEqual(self.link.resolve(), selected)
                ((cron_exit, starts_at_publication),) = at_publication
                self.assertEqual(cron_exit, 0)
                self.assertEqual(watchdog_starts()[starts_at_publication - 1], outgoing)
                # Nothing of the outgoing version starts after that, and a new cron run writes once.
                self.assertNotIn(outgoing, watchdog_starts()[starts_at_publication:])
                before = self.metric_count()
                fresh = subprocess.run(
                    ["sh", "-c", self.cron_command()],
                    env=rollout.watchdog_env(self.status_root, self.config_file), timeout=20, check=False,
                )
                self.assertEqual((fresh.returncode, self.metric_count() - before), (0, 1))
                self.assertEqual(watchdog_starts()[-1], selected)

    def test_cron_shell_that_never_goes_on_keeps_the_outgoing_selection(self) -> None:
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)
        self.spawn_supervisor(self.previous)
        shell = self.pause_cron_after_cd()
        with mock.patch.object(rollout, "WATCHDOG_EXIT_TIMEOUT_SECONDS", 0.5), self.assertRaisesRegex(
            SystemExit, rf"did not exit: \[{shell.pid}\].*previous supervisor verified",
        ):
            self.roll_out()
        self.assertIsNone(shell.poll())
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")
        self.assertNotIn(self.target, self.started())
        # Released, it runs the version that was kept.
        before = self.metric_count()
        shell.communicate("\n", timeout=PATIENCE_SECONDS)
        self.assertEqual((shell.returncode, self.metric_count() - before), (0, 1))

        real_restart = rollout.restart_with_watchdog
        shells: list[subprocess.Popen[str]] = []

        def started_then_fails(*args: object) -> str | None:
            self.assertIsNone(real_restart(*args))
            shells.append(self.pause_cron_after_cd())
            return "injected failure after start"

        with mock.patch.object(rollout, "WATCHDOG_EXIT_TIMEOUT_SECONDS", 0.5), \
             mock.patch.object(rollout, "restart_with_watchdog", started_then_fails), \
             self.assertRaises(SystemExit) as caught:
            self.roll_out()
        self.assertIn("rollback NOT done, selected runtime left in place", str(caught.exception))
        self.assertIn(f"did not exit: [{shells[0].pid}]", str(caught.exception))
        self.assertIsNone(shells[0].poll())
        self.assertEqual(self.link.resolve(), self.target)
        self.assertEqual(self.launcher.read_bytes(), rollout.status_launcher(self.link))

    def test_pending_entries_are_told_from_unrelated_shells(self) -> None:
        wrapper = self.root / "installed-watchdog-entry.sh"
        wrapper.write_text(
            f"cd {self.link}\necho ready\nread -r _\nexec bash scripts/run-supervisor-watchdog.sh --restart\n"
        )
        pause = "echo ready && read -r _ && "
        launch = "bash scripts/run-supervisor-watchdog.sh --restart"
        pending = {
            "cron": ("sh", "-c", f"cd {self.link} && {pause}{launch}"),
            "cron under bash": ("bash", "-c", f"cd {self.link} && {pause}{launch}"),
            "installed wrapper of any name": ("bash", str(wrapper)),
            "installed wrapper under sh": ("sh", str(wrapper)),
            "wrapper from inside scripts": ("bash", "-c", f"cd {self.link}/scripts && {pause}./run-supervisor-watchdog.sh"),
            "watchdog by path": ("sh", "-c", f"cd {self.link} && {pause}python3 .orchestrator/supervisor_watchdog.py"),
            "supervisor wrapper": ("sh", "-c", f"cd {self.link} && {pause}bash scripts/run-supervisor.sh"),
            "supervisor by path": ("bash", "-c", f"cd {self.link} && {pause}python3 -u .orchestrator/supervisor.py"),
            "status launcher": ("sh", "-c", f"cd {self.link} && {pause}scripts/ai-status.sh show CARD-1"),
            "status writer": ("sh", "-c", f"cd {self.link} && {pause}python3 scripts/ai_status.py show CARD-1"),
            "about to enter the old runtime by name": ("sh", "-c", f"{pause}cd {self.previous} && {launch}"),
        }
        unrelated = {
            "idle shell standing in the runtime": ("sh", "-c", f"cd {self.link} && {pause}true"),
            "schedule that has not entered yet": ("sh", "-c", f"{pause}cd {self.link} && {launch}"),
            "watchdog of another runtime": ("sh", "-c", f"cd {self.other} && {pause}{launch}"),
        }
        for expected, commands in ((True, pending), (False, unrelated)):
            for label, command in commands.items():
                with self.subTest(label):
                    shell = self.pause_shell(*command)
                    self.assertEqual(shell.pid in rollout.one_shot_pids(self.previous), expected)
                    self.link.unlink()
                    self.assertEqual(shell.pid in rollout.one_shot_pids(self.previous, self.link), expected)
                    self.link.symlink_to(self.previous)
                    self.assertIsNone(shell.poll())
                    shell.kill()

    def test_runs_that_can_only_partly_be_read_are_not_taken_for_gone(self) -> None:
        """Between two programs a process shows no arguments; another account's hides its directory."""
        wrapper = "scripts/run-supervisor-watchdog.sh"
        real_readlink = os.readlink

        def readlink(path: str | Path, **kwargs: object) -> str:
            if Path(path).name == "cwd" and not os.path.lexists(path):
                raise PermissionError(path)
            return real_readlink(path, **kwargs)

        for number, (label, argv, cwd, expected) in enumerate((
            ("exec in the runtime", [], self.previous, True),
            ("exec elsewhere", [], self.root, False),
            ("hidden, by relative path", ["bash", wrapper], None, True),
            ("hidden, by path into the runtime", ["bash", str(self.link / wrapper)], None, True),
            ("hidden, by path into another runtime", ["bash", str(self.other / wrapper)], None, False),
            ("hidden and unrelated", ["sleep", "60"], None, False),
        )):
            with self.subTest(label):
                process = self.root / f"process-{number}"
                process.mkdir()
                (process / "cmdline").write_bytes(b"".join(part.encode() + b"\0" for part in argv))
                if cwd is not None:
                    (process / "cwd").symlink_to(cwd)
                with mock.patch.object(rollout.os, "readlink", readlink):
                    self.assertEqual(rollout.runs_one_shot(process, self.previous, self.link), expected)

    def test_unrelated_shell_in_the_old_runtime_neither_blocks_nor_is_stopped(self) -> None:
        self.spawn_supervisor(self.previous)
        idle = self.pause_shell("sh", "-c", f"cd {self.link} && echo ready && read -r _ && echo done")
        with mock.patch.object(rollout, "WATCHDOG_EXIT_TIMEOUT_SECONDS", 2.0):
            self.assertEqual(self.roll_out(), 0)
        self.assertIsNone(idle.poll())
        self.assertEqual(idle.communicate("\n", timeout=10)[0], "done\n")

    def test_schedule_pinned_to_the_previous_runtime_refuses(self) -> None:
        """It names the version instead of the link, so retiring the link would not stop it."""
        old = self.spawn_supervisor(self.previous)
        units = self.root / "units"
        units.mkdir()
        service = units / supervisor_watchdog_install.SERVICE_NAME
        for root, refused in ((self.previous, True), (self.link, False)):
            for method in ("cron", "systemd"):
                with self.subTest(method, root=root.name), \
                     mock.patch.object(supervisor_watchdog_install.shutil, "which", return_value="/usr/bin/crontab"):
                    self.crontab = [supervisor_watchdog_install.render_cron_line(root)] if method == "cron" else []
                    service.write_text(
                        supervisor_watchdog_install.render_systemd_service(root) if method == "systemd" else ""
                    )
                    if not refused:
                        self.assertEqual(self.roll_out("--dry-run"), 0)
                        continue
                    for extra in ((), ("--dry-run",)):
                        with self.assertRaisesRegex(SystemExit, "refusing rollout: watchdog schedule names .*previous"):
                            self.roll_out(*extra)
                        self.assert_untouched(old, self.config_file.read_text(), None)

    def test_watchdog_after_the_previous_version_stopped_restarts_only_that_version(self) -> None:
        real_stop = rollout.stop_supervisors
        decisions: list[dict[str, object]] = []

        def stop_then_watchdog(runtime: Path, confirm: Callable[[], None]) -> str | None:
            failure = real_stop(runtime, confirm)
            if runtime == self.previous and not decisions:
                decisions.append(self.fire_watchdog())
            return failure

        self.spawn_supervisor(self.previous)
        with mock.patch.object(rollout, "stop_supervisors", stop_then_watchdog):
            self.assertEqual(self.roll_out(), 0)

        # The lock was still free: the watchdog restarted the stopped version
        # through the unchanged link, and the switch stopped it again first.
        (decision,) = decisions
        self.assertEqual(decision["decision"], "restart_supervisor")
        self.assertFalse(rollout.common.pid_is_alive(decision["new_pid"]))
        self.assertEqual(self.started(), [self.previous, self.previous, self.target])
        self.assertEqual(rollout.common.iter_supervisor_pids(self.previous), [])
        self.assertEqual(len(rollout.common.iter_supervisor_pids(self.target)), 1)

    def test_supervisor_started_late_by_an_old_watchdog_is_gone_before_publication(self) -> None:
        """The run saw the singleton free; its detached child has not reached the lock yet."""
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)
        real_stop, real_retire = rollout.stop_supervisors, rollout.retire_runtime_link
        real_point, real_restart = rollout.point_link, rollout.restart_with_watchdog
        start = "                new_pid, log_path = start_supervisor(config, settings, now)\n"
        for direction, outgoing, selected in (
            ("switch", self.previous, self.target), ("rollback", self.target, self.previous),
        ):
            with self.subTest(direction):
                if self.link.resolve() != self.previous:
                    rollout.common.terminate_supervisor_processes(self.target)
                    replace_link(self.link, self.previous)
                if not rollout.common.iter_supervisor_pids(self.previous):
                    self.spawn_supervisor(self.previous)
                decided, go_on, before_lock = (self.root / f"{direction}-{name}" for name in ("decided", "go-on", "child"))
                late: list[subprocess.Popen[str]] = []
                at_publication: list[tuple[dict[str, object], list[int]]] = []

                def stop(
                    runtime: Path, confirm: Callable[[], None], *,
                    outgoing=outgoing, late=late, decided=decided, go_on=go_on, before_lock=before_lock,
                ) -> str | None:
                    failure = real_stop(runtime, confirm)
                    if runtime == outgoing and not late:
                        # Held only from here on: the version itself has started normally.
                        watchdog = runtime / ".orchestrator" / "supervisor_watchdog.py"
                        source = watchdog.read_text()
                        self.assertEqual(source.count(start), 1)
                        watchdog.write_text(source.replace(start, (
                            f"                Path({str(decided)!r}).touch()\n"
                            f"                while not Path({str(go_on)!r}).exists():\n"
                            "                    __import__('time').sleep(0.02)\n" + start
                        )))
                        supervisor = runtime / ".orchestrator" / "supervisor.py"
                        supervisor.write_text(
                            f"import pathlib, time\npathlib.Path({str(before_lock)!r}).touch()\ntime.sleep(60)\n"
                            + supervisor.read_text()
                        )
                        late.append(subprocess.Popen(
                            ["bash", "scripts/run-supervisor-watchdog.sh",
                             "--config", str(self.config_file), "--restart", "--json"],
                            cwd=self.link, env=rollout.watchdog_env(self.status_root, self.config_file),
                            stdout=subprocess.PIPE, text=True,
                        ))
                        self.addCleanup(late[0].communicate)
                        self.addCleanup(late[0].kill)
                        self.wait_for(decided)
                    return failure

                def retire(link: Path, runtime: Path, *, outgoing=outgoing, go_on=go_on, before_lock=before_lock) -> None:
                    if runtime == outgoing:
                        go_on.touch()
                        self.wait_for(before_lock)
                    real_retire(link, runtime)

                def point(
                    link: Path, runtime: Path, *,
                    outgoing=outgoing, selected=selected, late=late, at_publication=at_publication,
                ) -> object:
                    if runtime == selected and late:
                        decision = json.loads(late[0].communicate(timeout=PATIENCE_SECONDS)[0])
                        at_publication.append((decision, rollout.common.iter_supervisor_pids(outgoing)))
                    return real_point(link, runtime)

                def restart(*args: object, direction=direction) -> str | None:
                    failure = real_restart(*args)
                    return failure if direction == "switch" else "injected failure after start"

                with mock.patch.object(rollout, "stop_supervisors", stop), \
                     mock.patch.object(rollout, "retire_runtime_link", retire), \
                     mock.patch.object(rollout, "point_link", point), \
                     mock.patch.object(rollout, "restart_with_watchdog", restart):
                    if direction == "switch":
                        self.assertEqual(self.roll_out(), 0)
                    else:
                        with self.assertRaisesRegex(SystemExit, "injected failure.*previous supervisor verified"):
                            self.roll_out()

                ((decision, running),) = at_publication
                self.assertEqual((decision["decision"], decision["lock_held"]), ("restart_supervisor", False))
                self.assertIsNotNone(decision["new_pid"])
                self.assertEqual(running, [])
                self.assertFalse(rollout.common.pid_is_supervisor_process(decision["new_pid"], outgoing))
                self.assertEqual(self.link.resolve(), selected)
                self.assertEqual(len(rollout.common.iter_supervisor_pids(selected)), 1)
                self.install_runtime(outgoing)

    def test_late_supervisor_that_will_not_stop_keeps_the_outgoing_selection(self) -> None:
        self.spawn_supervisor(self.previous)
        real_stop, real_retire = rollout.stop_supervisors, rollout.retire_runtime_link
        retired: list[Path] = []

        def retire(link: Path, runtime: Path) -> None:
            real_retire(link, runtime)
            retired.append(runtime)

        def stop(runtime: Path, confirm: Callable[[], None]) -> str | None:
            return real_stop(runtime, confirm) or (f"supervisors of {runtime} did not stop: [1]" if retired else None)

        with mock.patch.object(rollout, "retire_runtime_link", retire), \
             mock.patch.object(rollout, "stop_supervisors", stop), \
             self.assertRaisesRegex(SystemExit, r"did not stop: \[1\]; previous.*kept; previous supervisor verified"):
            self.roll_out()
        self.assertEqual(retired, [self.previous])
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")
        self.assertNotIn(self.target, self.started())

        # The rollback stops the selected version the same way, and keeps it as well.
        def retire_target(link: Path, runtime: Path) -> None:
            real_retire(link, runtime)
            if runtime == self.target:
                retired.append(runtime)

        retired.clear()
        with mock.patch.object(rollout, "retire_runtime_link", retire_target), \
             mock.patch.object(rollout, "stop_supervisors", stop), \
             mock.patch.object(rollout, "restart_with_watchdog", return_value="injected start failure"), \
             self.assertRaisesRegex(SystemExit, r"rollback NOT done, selected runtime left.*did not stop: \[1\]"):
            self.roll_out()
        self.assertEqual(retired, [self.target])
        self.assertEqual(self.link.resolve(), self.target)
        self.assertEqual(self.launcher.read_bytes(), rollout.status_launcher(self.link))

    def test_watchdog_while_the_selection_changes_starts_no_version(self) -> None:
        """Neither at publication nor during the rollback of a failed start."""
        real_point = rollout.point_link
        decisions: list[dict[str, object]] = []

        def point_then_watchdog(link: Path, target: Path) -> object:
            published = real_point(link, target)
            decisions.append(self.fire_watchdog())
            self.assertEqual(rollout.common.iter_supervisor_pids(self.previous), [])
            self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
            return published

        self.spawn_supervisor(self.previous)
        real_restart = rollout.restart_with_watchdog

        def started_then_fails(*args: object) -> str | None:
            self.assertIsNone(real_restart(*args))
            return "injected failure after start"

        with mock.patch.object(rollout, "point_link", point_then_watchdog), \
             mock.patch.object(rollout, "restart_with_watchdog", started_then_fails), \
             self.assertRaisesRegex(SystemExit, "injected failure after start.*previous supervisor verified"):
            self.roll_out()

        self.assertEqual([(entry["new_pid"], entry["lock_held"]) for entry in decisions], [(None, True)] * 2)
        self.assertEqual(self.started(), [self.previous, self.target, self.previous])
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(self.launcher.read_text(), "old writer\n")


class ConcurrentSelectionRolloutTests(SwitchOrderHarness):
    """Only the rollout that still holds the selection may stop, switch, restore or start anything."""

    def setUp(self) -> None:
        super().setUp()
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)

    def select_elsewhere(
        self, runtime: Path, *, starts: bool = True, stops: bool = True, moved: bool = False, reports: bool = False,
    ) -> Callable[[], None]:
        """Select ``runtime`` as a rollout without the turn lock does, and return the check that it was left alone.

        That is every version up to this one: it stops what is selected,
        replaces the launcher and the link, and has a watchdog start the rest.
        Here the link comes first, so that a rollout running beside this cannot
        find its supervisor gone while the selection is still its own.
        Without ``stops`` it had read the link earlier and does not know what is
        selected now. ``moved`` allows for the link having been put back, ``reports``
        for a watchdog run already under way to record what it did.
        """
        selected = self.link.resolve() if stops and self.link.is_symlink() else None
        self.launcher.write_text(f"writer of {runtime.name}\n")
        replace_link(self.link, runtime)
        if selected is not None:
            self.assertNotIn(False, rollout.common.terminate_supervisor_processes(selected).values())
        processes = [self.spawn_supervisor(runtime)] if starts else []
        # A scheduled run of the new selection is still busy, as in review round 48.
        busy = self.root / f"busy-{runtime.name}" / "supervisor_watchdog.py"
        busy.parent.mkdir(exist_ok=True)
        busy.write_text("print('ready', flush=True)\ninput()\n")
        processes.append(self.pause_shell(sys.executable, str(busy), cwd=runtime))
        self.spawned.append(processes[-1])
        self.assertIn(processes[-1].pid, rollout.one_shot_pids(runtime))

        def state() -> tuple[object, ...]:
            entry = self.link.lstat()
            return (
                (None if moved else (entry.st_ino, entry.st_mtime_ns), os.readlink(self.link)),
                self.launcher.read_bytes(), self.launcher.stat().st_mtime_ns,
                self.started(), None if reports else self.metric_count(), [process.poll() for process in processes],
            )

        before = state()

        def assert_left_alone() -> None:
            self.assertEqual(state(), before)
            self.assertEqual(before[-1], [None] * len(processes))
            # What was selected elsewhere is also the only version that can run from here on.
            decision = self.fire_watchdog()
            self.assertEqual(decision["new_pid"] is None, starts)
            for other in {self.previous, self.target, self.other}:
                self.assertEqual(len(rollout.common.iter_supervisor_pids(other)), int(other == runtime), other.name)

        return assert_left_alone

    def roll_out_while(
        self, name: str, select: Callable[[], Callable[[], None]], *,
        when: Callable[..., bool] = lambda *_: True, result: object = None,
    ) -> tuple[str, Callable[[], None]]:
        """Roll out, with ``select`` happening once, right after the first matching call of ``rollout.<name>``."""
        real = getattr(rollout, name)
        calls: list[object] = []
        checks: list[Callable[[], None]] = []

        def interleaved(*args: object, **kwargs: object) -> object:
            if calls or not when(*args):
                return real(*args, **kwargs)
            calls.append(args)
            returned = real(*args, **kwargs)
            checks.append(select())
            return returned if result is None else result

        with mock.patch.object(rollout, name, interleaved), self.assertRaises(SystemExit) as caught:
            self.roll_out()
        (assert_left_alone,) = checks
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        return str(caught.exception), assert_left_alone

    def start_from(self, selected: Path | None) -> None:
        self.stop_everything()
        self.stdout = io.StringIO()
        self.link.unlink(missing_ok=True)
        self.launcher.write_text("old writer\n")
        if selected is not None:
            self.link.symlink_to(selected)
            self.spawn_supervisor(selected)

    def test_selection_replaced_before_the_switch_is_neither_stopped_nor_replaced(self) -> None:
        """Round 48: the rollout had read A when another one put B into service."""
        for case, selected, elsewhere in (
            ("another version", self.previous, self.other),
            ("the same version again", self.previous, self.previous),
            ("the version this rollout wants", self.previous, self.target),
            ("while reloading", self.target, self.other),
            ("while reloading, the same version", self.target, self.target),
            ("first installation", None, self.other),
        ):
            with self.subTest(case):
                self.start_from(selected)
                message, assert_left_alone = self.roll_out_while(
                    "snapshot_file", partial(self.select_elsewhere, elsewhere),
                )
                self.assertIn("supervisor rollout abandoned", message)
                self.assertNotIn("previous supervisor", message)
                assert_left_alone()

    def test_selection_replaced_during_the_switch_is_not_put_back(self) -> None:
        def retired(*_args: object) -> bool:
            return not self.link.is_symlink()

        for case, name, when, starts, failure in (
            # The stop that fails because of it does not bring A back either.
            ("while stopping", "stop_supervisors", lambda *_: True, True, None),
            ("stop timed out", "stop_supervisors", lambda *_: True, True, "supervisors did not stop: [1]"),
            # From here on this rollout holds the singleton lock.
            ("while waiting for the last runs", "wait_for_one_shot_exit", lambda *_: True, False, None),
            ("while the link is away", "one_shot_pids", retired, False, None),
            ("runs left while the link is away", "one_shot_pids", retired, False, [1]),
            ("late child while the link is away", "stop_supervisors", retired, False, "supervisors did not stop: [1]"),
            ("just before publication", "require_settled_human_records", retired, False, None),
        ):
            with self.subTest(case):
                self.start_from(self.previous)
                message, assert_left_alone = self.roll_out_while(
                    name, partial(self.select_elsewhere, self.other, starts=starts),
                    when=when, result=failure,
                )
                self.assertIn("supervisor rollout abandoned", message)
                self.assertNotIn("previous supervisor", message)
                assert_left_alone()

    def test_selection_made_between_the_last_check_and_the_change_is_kept(self) -> None:
        """Round 49: an older rollout, which takes no lock, published C right before A was unlinked."""
        for case, call, nth, elsewhere in (
            ("retiring", "rename", 1, self.other),
            ("retiring, the same version again", "rename", 1, self.previous),
            ("publishing", "link", 1, self.other),
            ("publishing, the same version", "link", 1, self.target),
            ("retiring in the rollback", "rename", 2, self.other),
            ("publishing in the rollback", "link", 2, self.other),
        ):
            with self.subTest(case):
                self.start_from(self.previous)
                started = self.started()
                real = getattr(os, call)
                changes: list[object] = []
                checks: list[Callable[[], None]] = []

                def at_the_change(
                    *args: object, case=case, call=call, nth=nth, elsewhere=elsewhere, real=real,
                    changes=changes, checks=checks, **kwargs: object,
                ) -> object:
                    if self.link in args:
                        changes.append(args)
                        if len(changes) == nth:
                            # The rollout holds the singleton lock, so nothing can be started yet.
                            checks.append(self.select_elsewhere(elsewhere, starts=False, moved=call == "rename"))
                    return real(*args, **kwargs)

                with mock.patch.object(rollout, "restart_with_watchdog", return_value="injected start failure"), \
                     mock.patch.object(os, call, at_the_change), self.assertRaises(SystemExit) as caught:
                    self.roll_out()
                message = str(caught.exception)
                self.assertIn("supervisor rollout abandoned", message)
                self.assertNotIn("previous supervisor", message)
                self.assertEqual("injected start failure" in message, nth == 2)
                self.assertEqual(self.started(), started)
                checks[0]()
                self.assertEqual([entry.name for entry in self.link.parent.glob(f".{self.link.name}.*")], [])

    def test_version_started_by_this_rollout_does_not_outlive_its_selection(self) -> None:
        """An older rollout that had read A stops only A, so B, or A once restored, would keep the singleton."""
        for case, name, failure, started in (
            ("after the start", "restart_with_watchdog", None, self.target),
            ("after a failed start", "restart_with_watchdog", "injected failure after start", self.target),
            ("after the recovery", "recover_previous_runtime", None, self.previous),
        ):
            with self.subTest(case):
                self.start_from(self.previous)
                recovering = name == "recover_previous_runtime"
                real_restart = rollout.restart_with_watchdog

                def fails(*args: object, real_restart=real_restart) -> str:
                    self.assertIsNone(real_restart(*args))
                    return "injected failure after start"

                def select(started=started) -> Callable[[], None]:
                    self.assertEqual(len(rollout.common.iter_supervisor_pids(started)), 1)
                    return self.select_elsewhere(self.other, starts=False, stops=False)

                failing = mock.patch.object(rollout, "restart_with_watchdog", fails)
                with failing if recovering else contextlib.nullcontext():
                    message, assert_left_alone = self.roll_out_while(name, select, result=failure)
                self.assertIn("supervisor rollout abandoned", message)
                self.assertIn(f"{started.name} was stopped again", message)
                assert_left_alone()

    def test_start_is_refused_once_something_else_is_selected(self) -> None:
        """The selection changes after the last check of the rollout and before its watchdog runs."""
        self.start_from(self.previous)
        real_run = subprocess.run
        checks: list[Callable[[], None]] = []

        def select_then_run(args: list[str], **kwargs: object) -> object:
            if not checks and str(self.target / "scripts" / "run-supervisor-watchdog.sh") in args:
                checks.append(self.select_elsewhere(self.other, starts=False))
            return real_run(args, **kwargs)

        with mock.patch.object(rollout.subprocess, "run", select_then_run), \
             self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned.*watchdog exited 75"):
            self.roll_out()
        checks[0]()

    # Where a start can be overtaken: file, the line it is held before.
    START_STAGES = {
        "shell before the watchdog": ("scripts/run-supervisor-watchdog.sh", "exec python3 "),
        "watchdog has checked": (".orchestrator/supervisor_watchdog.py", "    result = run_watchdog("),
        "watchdog has decided": (".orchestrator/supervisor_watchdog.py", "                new_pid, log_path = start_supervisor("),
        "supervisor before the lock": (".orchestrator/supervisor.py", "lock = open("),
        "supervisor holds the lock": (".orchestrator/supervisor.py", 'if "ORCH_RUNTIME_SELECTION" in os.environ:'),
        "supervisor serves, not proven": (".orchestrator/supervisor.py", "now = time.strftime("),
    }
    # Where a supervisor has read the runtime state and not yet saved it.
    SAVE_STAGE = {"supervisor has read its state": (".orchestrator/supervisor.py", "    runtime_state.save_runtime_state(")}

    def hold_start(self, runtime: Path, stage: str, name: str) -> tuple[Path, Path]:
        """Have the next start of ``runtime`` stop at ``stage``, touch the first path and wait for the second."""
        reached, go_on = self.root / f"{name}-reached", self.root / f"{name}-go-on"
        relative, line = {**self.START_STAGES, **self.SAVE_STAGE}[stage]
        script = runtime / relative
        source = script.read_text()
        self.assertEqual(source.count("\n" + line), 1)
        indent = line[: len(line) - len(line.lstrip())]
        pause = (
            f"touch {reached}; while [ ! -e {go_on} ]; do sleep 0.02; done\n" if script.suffix == ".sh" else
            f"{indent}import pathlib as held, time as clock\n{indent}held.Path({str(reached)!r}).touch()\n"
            f"{indent}while not held.Path({str(go_on)!r}).exists(): clock.sleep(0.02)\n"
        )
        script.write_text(source.replace("\n" + line, "\n" + pause + line))
        return reached, go_on

    def assert_overtaken_start_leaves_no_trace(
        self, direction: str, stage: str, *, starts: bool, saved_late: bool = False,
    ) -> None:
        """C is selected while the start this rollout asked for is held at ``stage``.

        With ``saved_late`` C's supervisor has read the runtime state before this
        rollout takes its start back, and saves it only afterwards.
        """
        name = f"{direction}-{stage}-{starts}-{saved_late}".replace(" ", "-").replace(",", "")
        runtime = self.target if direction in {"switch", "reload"} else self.previous
        self.start_from(self.target if direction == "reload" else self.previous)
        # A single charge left behind would keep C from being started.
        self.write_config(max_restarts_per_window=1)
        self.write_attempts()
        # Nor is the safe mode left by an earlier start of C taken for one of this rollout.
        state = json.loads(self.state_file.read_text())
        state.pop("watchdog", None)
        self.state_file.write_text(json.dumps(state))
        for installed in (self.previous, self.target, self.other):
            self.install_runtime(installed, starts=str(self.starts))
        checks: list[Callable[[], None]] = []
        errors: list[BaseException] = []
        overtaking: list[threading.Thread] = []
        refunding = contextlib.nullcontext()
        if saved_late:
            self.assertTrue(starts)
            read, saves = self.hold_start(self.other, "supervisor has read its state", f"{name}-save")
            real_refund = rollout.refund_starts

            def refund_while_read(*args: object) -> str:
                self.wait_for(read)
                try:
                    # C has read the lost start's safe mode, not merely an empty
                    # snapshot. Prove it was refunded before C can save it late.
                    before = json.loads(self.state_file.read_text())["watchdog"]
                    self.assertIsNotNone(before["safe_mode_until"])
                    self.assertTrue(before["safe_mode_start_id"])
                    result = real_refund(*args)
                    self.assertEqual(result, "")
                    after = json.loads(self.state_file.read_text())["watchdog"]
                    for field in ("safe_mode_until", "safe_mode_reason", "safe_mode_started_at", "safe_mode_start_id"):
                        self.assertIsNone(after[field], field)
                    return result
                finally:
                    saves.touch()

            refunding = mock.patch.object(rollout, "refund_starts", refund_while_read)

        def hold() -> None:
            reached, go_on = self.hold_start(runtime, stage, name)

            def overtake() -> None:
                try:
                    self.wait_for(reached)
                    checks.append(self.select_elsewhere(
                        self.other, starts=starts, reports=stage != "shell before the watchdog",
                        # A supervisor in service has to go before C's can start.
                        stops=starts and stage == "supervisor serves, not proven",
                    ))
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    go_on.touch()

            overtaking.append(threading.Thread(target=overtake))
            overtaking[0].start()

        def fail_then_hold(*_args: object) -> str:
            hold()
            return "injected start failure"

        def fail_to_retire(*_args: object) -> None:
            hold()
            raise RuntimeError("injected switch failure")

        if direction == "recovery":
            injected = mock.patch.object(rollout, "restart_with_watchdog", fail_then_hold)
        elif direction == "kept":
            injected = mock.patch.object(rollout, "retire_runtime_link", fail_to_retire)
        else:
            hold()
            injected = contextlib.nullcontext()
        with injected, refunding, self.assertRaises(SystemExit) as caught:
            self.roll_out()
        overtaking[0].join(timeout=PATIENCE_SECONDS)
        self.assertFalse(overtaking[0].is_alive(), "overtaking selection did not finish")
        self.assertEqual(errors, [])
        self.assertEqual(len(checks), 1)
        if saved_late:
            # What C's supervisor recorded of itself is kept.
            self.assertEqual(
                [json.loads(self.state_file.read_text())["supervisor"]["pid"]],
                rollout.common.iter_supervisor_pids(self.other),
            )
        message = str(caught.exception)
        self.assertIn("supervisor rollout abandoned", message)
        self.assertIn(f"{runtime.name} was stopped again", message)
        self.assertNotIn("previous supervisor", message)
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        self.assertEqual(rollout.common.iter_supervisor_pids(runtime), [])
        self.assertEqual(self.charged(), [])
        self.assertIsNone(self.safe_mode())
        checks[0]()

    def overtake_every_stage(self, direction: str, *stages: str) -> None:
        for stage in stages or self.START_STAGES:
            for starts in (False, True):
                if starts and stage == "supervisor holds the lock":
                    continue  # Nothing else can start while it is held.
                with self.subTest(direction, stage=stage, other_started=starts):
                    self.assert_overtaken_start_leaves_no_trace(direction, stage, starts=starts)

    def test_start_overtaken_by_another_selection_neither_starts_it_nor_stays(self) -> None:
        """Round 50: the check had passed, and the watchdog of whatever the link named by then ran."""
        self.overtake_every_stage("switch")

    def test_recovery_overtaken_by_another_selection_neither_starts_it_nor_stays(self) -> None:
        self.overtake_every_stage("recovery")

    def test_other_starts_overtaken_by_another_selection_neither_start_it_nor_stay(self) -> None:
        for direction in ("reload", "kept"):
            self.overtake_every_stage(direction, "supervisor before the lock", "supervisor serves, not proven")

    def test_late_save_of_another_selection_does_not_bring_back_a_refunded_safe_mode(self) -> None:
        """Merge queue of #2224: C's supervisor read the safe mode of the lost start and saved after the refund."""
        for direction in ("switch", "recovery", "reload", "kept"):
            with self.subTest(direction):
                self.assert_overtaken_start_leaves_no_trace(
                    direction, "supervisor serves, not proven", starts=True, saved_late=True,
                )

    def test_start_is_not_charged_to_a_selection_made_meanwhile(self) -> None:
        """Round 51: C could not be started, because the start that lost to it had used up the budget."""
        watchdog = self.target / ".orchestrator" / "supervisor_watchdog.py"
        current = watchdog.read_text()
        bound = "    bound = RUNTIME_SELECTION_ENV_VAR in os.environ\n"
        self.assertEqual(current.count(bound), 1)
        self.write_config(max_restarts_per_window=1)
        for case, owner, name, source in (
            ("before the charge", rollout, "wait_for_loaded_runtime", current),
            ("while it is charged", rollout.supervisor_watchdog, "charge_restart", current),
            # It was settled, whether proven or failed, and the rollout went on.
            ("after the charge", rollout, "restart_with_watchdog", current),
            # A version from before this charges the start itself.
            ("already charged", rollout, "wait_for_loaded_runtime", current.replace(bound, "    bound = False\n")),
        ):
            with self.subTest(case):
                watchdog.write_text(source)
                self.write_attempts()
                self.start_from(self.previous)
                real = getattr(owner, name)
                checks: list[Callable[[], None]] = []

                def overtaken(*args: object, real=real, checks=checks) -> object:
                    result = real(*args)
                    self.assertIsNotNone(self.safe_mode())
                    checks.append(self.select_elsewhere(self.other, starts=False, stops=False))
                    return result

                with mock.patch.object(owner, name, overtaken), \
                     self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
                    self.roll_out()
                self.assertEqual(self.charged(), [])
                self.assertIsNone(self.safe_mode())
                checks[0]()

    def assert_winner_starts(self, elsewhere: Path, *, nth: int = 1, straddles: bool = False) -> None:
        """``elsewhere`` is selected right after the ``nth`` charge, and its watchdog runs before the refund.

        ``straddles`` has that run read the restart state before the refund and
        write it afterwards, unless the two exclude each other.
        """
        reached, go_on = self.root / "probe-reached", self.root / "probe-go-on"
        for path in (reached, go_on):
            path.unlink(missing_ok=True)
        real_charge = rollout.supervisor_watchdog.charge_restart
        real_refund = rollout.supervisor_watchdog.refund_restart
        real_restart = rollout.restart_with_watchdog
        charges: list[object] = []
        probes: list[dict[str, object]] = []
        errors: list[BaseException] = []

        def probe() -> None:
            try:
                probes.append(self.fire_watchdog())
            except BaseException as exc:
                errors.append(exc)

        probing = threading.Thread(target=probe)

        def charge(*args: object) -> None:
            real_charge(*args)
            charges.append(args)
            if len(charges) != nth:
                return
            self.assertEqual(len(self.charged()), nth)
            self.select_elsewhere(elsewhere, starts=False)
            probing.start()
            if straddles:
                self.wait_for(reached)
            else:
                probing.join(timeout=PATIENCE_SECONDS)

        def refund(*args: object) -> None:
            release = threading.Timer(1.0, go_on.touch)
            release.start()
            real_refund(*args)
            release.join()
            probing.join(timeout=PATIENCE_SECONDS)

        def restart(*args: object) -> str | None:
            return real_restart(*args) or ("injected failure after start" if nth == 2 else None)

        with mock.patch.object(rollout.supervisor_watchdog, "charge_restart", charge), \
             mock.patch.object(rollout.supervisor_watchdog, "refund_restart", refund), \
             mock.patch.object(rollout, "restart_with_watchdog", restart), \
             self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
            self.roll_out()
        self.assertEqual(errors, [])
        self.assertEqual((probes[0]["decision"], probes[0]["new_pid"]), ("suppress_restart", None))
        self.assertRegex(str(probes[0]["reason"]), "^restart_budget_(window|hour)_exhausted$")
        self.assertEqual(self.charged(), [])
        self.assertIsNone(self.safe_mode())
        self.assertEqual(self.link.resolve(), elsewhere)

        decision = self.fire_watchdog()
        self.assertEqual((decision["decision"], decision["reason"]), ("restart_supervisor", "pid_not_alive"))
        self.assertEqual(self.charged(), [decision["new_pid"]])
        self.assertIsNotNone(self.safe_mode())
        for runtime in (self.previous, self.target, self.other):
            self.assertEqual(
                rollout.common.iter_supervisor_pids(runtime), [decision["new_pid"]] if runtime == elsewhere else [],
            )

    def test_circuit_opened_by_a_lost_start_does_not_outlive_it(self) -> None:
        """Round 52: the winner's watchdog had run between the charge and the refund, and opened the circuit."""
        for case, budget, elsewhere, options in (
            ("window", {"max_restarts_per_window": 1}, self.other, {}),
            ("hour", {"max_restarts_per_hour": 1}, self.other, {}),
            ("the same directory again", {"max_restarts_per_window": 1}, self.target, {}),
            # Both the start that failed and the recovery had been charged.
            ("recovery", {"max_restarts_per_window": 2}, self.other, {"nth": 2}),
            ("run straddles the refund", {"max_restarts_per_window": 1}, self.other, {"straddles": True}),
        ):
            with self.subTest(case):
                self.write_config(**{"max_restarts_per_window": 100, "max_restarts_per_hour": 100, **budget})
                self.write_attempts()
                self.start_from(self.previous)
                if options.get("straddles"):
                    watchdog = self.other / ".orchestrator" / "supervisor_watchdog.py"
                    decided = "    result = summarize_decision(\n"
                    source = watchdog.read_text()
                    self.assertEqual(source.count(decided), 1)
                    reached, go_on = self.root / "probe-reached", self.root / "probe-go-on"
                    watchdog.write_text(source.replace(
                        decided,
                        f"    Path({str(reached)!r}).touch()\n"
                        f"    while not Path({str(go_on)!r}).exists(): time.sleep(0.02)\n" + decided,
                    ))
                self.assert_winner_starts(elsewhere, **options)

    def roll_out_beside_a_scheduled_start(
        self, runtime: Path, stage: str | None, name: str, *, first: bool = True,
    ) -> tuple[str | None, dict[str, object], dict[str, object]]:
        """Roll out while a scheduled run starts ``runtime`` as well, ``first`` or after the rollout did.

        The start that came first is held at ``stage`` until the other run has
        decided. Returns why the rollout failed, and what the two runs decided.
        """
        reached, go_on = self.hold_start(runtime, stage, name) if stage else (None, None)
        if not first:
            script = runtime / self.START_STAGES[stage][0]
            script.write_text(script.read_text().replace(
                "while not held.", "while 'ORCH_RUNTIME_SELECTION' in os.environ and not held.",
            ))
        real_run = subprocess.run
        scheduled: list[dict[str, object]] = []
        own: list[dict[str, object]] = []

        def schedule() -> None:
            scheduled.append(self.fire_watchdog(serves=not first or stage != "supervisor before the lock"))

        def run(args: list[str], **kwargs: object) -> object:
            if own or str(runtime / "scripts" / "run-supervisor-watchdog.sh") not in args:
                return real_run(args, **kwargs)
            if first:
                schedule()
            if first and reached:
                self.wait_for(reached)
            result = real_run(args, **kwargs)
            own.append(json.loads(result.stdout))
            if not first:
                self.wait_for(reached)
                schedule()
            if go_on:
                go_on.touch()
            return result

        with mock.patch.object(rollout.subprocess, "run", run):
            try:
                self.assertEqual(self.roll_out(), 0)
                message = None
            except SystemExit as exc:
                message = str(exc)
        return message, scheduled[0], own[0]

    def test_scheduled_start_of_the_selected_version_is_proven_like_its_own(self) -> None:
        """Round 53: cron had started the version just selected, and the rollout took that for a failure."""
        for case, backoff, selected, stage, first, refusal in (
            ("no heartbeat yet", 0, None, "supervisor serves, not proven", True, "supervisor_started_elsewhere:missing_heartbeat"),
            ("counted, not at the lock yet", 30, self.previous, "supervisor before the lock", True, "restart_backoff_active"),
            ("heartbeat recorded", 0, self.previous, None, True, "supervisor_healthy"),
            ("own start is late for the lock", 0, self.previous, "supervisor before the lock", False, None),
        ):
            with self.subTest(case):
                self.write_config(backoff_schedule_seconds=[backoff])
                self.write_attempts()
                self.state_file.unlink(missing_ok=True)
                self.install_runtime(self.target, starts=str(self.starts))
                self.start_from(selected)
                message, scheduled, own = self.roll_out_beside_a_scheduled_start(
                    self.target, stage, case.replace(" ", "-").replace(",", ""), first=first,
                )
                self.assertIsNone(message)
                if refusal:
                    self.assertEqual((own["reason"], own["new_pid"]), (refusal, None))
                else:
                    self.assertIsNotNone(own["new_pid"])
                self.assertEqual(self.link.resolve(), self.target)
                self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [scheduled["new_pid"]])
                # One supervisor was started for good, and it counts once.
                self.assertEqual(self.charged(), [scheduled["new_pid"]])
                self.assertIn("rollout complete", self.stdout.getvalue())

    def test_scheduled_start_that_is_not_the_selected_version_is_rolled_back(self) -> None:
        self.install_runtime(self.target, sha="2" * 40, starts=str(self.starts))
        self.start_from(self.previous)
        self.state_file.unlink()
        with mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS", 5.0):
            message, _, own = self.roll_out_beside_a_scheduled_start(
                self.target, "supervisor serves, not proven", "wrong-code",
            )
        self.assertEqual(own["reason"], "supervisor_started_elsewhere:missing_heartbeat")
        self.assertRegex(str(message), "supervisor_started_elsewhere.*loaded code.*restored previous runtime")
        self.assertEqual(self.link.resolve(), self.previous)
        self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])

    def test_scheduled_start_of_the_previous_version_counts_as_its_recovery(self) -> None:
        self.write_config(backoff_schedule_seconds=[30])
        self.start_from(self.previous)
        with mock.patch.object(rollout, "restart_with_watchdog", return_value="injected start failure"):
            message, scheduled, own = self.roll_out_beside_a_scheduled_start(
                self.previous, "supervisor before the lock", "recovery-beside-cron",
            )
        self.assertEqual(own["reason"], "restart_backoff_active")
        self.assertIn("previous supervisor verified", str(message))
        self.assertEqual(rollout.common.iter_supervisor_pids(self.previous), [scheduled["new_pid"]])

    def test_scheduled_start_relied_on_is_taken_back_with_the_selection(self) -> None:
        self.write_config(max_restarts_per_window=1)
        self.start_from(self.previous)
        self.write_attempts()
        real_wait = rollout.wait_for_loaded_runtime

        def overtaken(*args: object) -> str | None:
            result = real_wait(*args)
            self.assertEqual(len(self.charged()), 1)
            self.assertIsNotNone(self.safe_mode())
            self.select_elsewhere(self.other, starts=False, stops=False)
            return result

        with mock.patch.object(rollout, "wait_for_loaded_runtime", overtaken):
            message, scheduled, own = self.roll_out_beside_a_scheduled_start(self.target, None, "relied-on")
        self.assertIsNone(own["new_pid"])
        self.assertIsNotNone(scheduled["new_pid"])
        self.assertIn("supervisor rollout abandoned", str(message))
        self.assertEqual((self.charged(), self.safe_mode()), ([], None))
        self.assertIsNotNone(self.fire_watchdog()["new_pid"])

    def test_refund_leaves_the_safe_mode_of_a_winner_started_in_the_same_second(self) -> None:
        """Round 53: with a relative state file the refund sees nothing of the winner's attempt."""
        stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
        line = "    now = datetime.now(UTC).replace(microsecond=0)"
        for runtime in (self.target, self.other):
            script = runtime / ".orchestrator" / "supervisor_watchdog.py"
            source = script.read_text()
            self.assertEqual(source.count(line), 1)
            script.write_text(source.replace(line, f"    now = datetime.fromisoformat({stamp!r})"))
        real_charge = rollout.supervisor_watchdog.charge_restart
        for case, state_file, winners in (
            ("shared", str(self.watchdog_state), self.watchdog_state),
            ("one each", ".orchestrator/watchdog-state.json", self.other / ".orchestrator" / "watchdog-state.json"),
        ):
            with self.subTest(case):
                self.write_config(state_file=state_file, max_restarts_per_window=100, max_restarts_per_hour=100)
                self.write_attempts()
                self.start_from(self.previous)
                won: list[tuple[object, object]] = []

                def charge(*args: object, won=won) -> None:
                    real_charge(*args)
                    self.select_elsewhere(self.other, starts=False)
                    won.append((self.fire_watchdog()["new_pid"], self.safe_mode()))

                with mock.patch.object(rollout.supervisor_watchdog, "charge_restart", charge), \
                     self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
                    self.roll_out()
                ((new_pid, safe_mode),) = won
                self.assertIsNotNone(new_pid)
                self.assertIsNotNone(safe_mode)
                self.assertEqual(self.safe_mode(), safe_mode)
                self.assertEqual(
                    [attempt["new_pid"] for attempt in json.loads(winners.read_text())["restart_attempts"]], [new_pid],
                )
                self.assertEqual(rollout.common.iter_supervisor_pids(self.other), [new_pid])

    def test_directory_selected_again_while_it_is_stopped_keeps_its_new_supervisor(self) -> None:
        """Round 51: supervisors are found by directory, which the later selection of it shares."""
        real_stop = rollout.stop_supervisors
        real_terminate = rollout.common.terminate_supervisor_processes
        real_restart = rollout.restart_with_watchdog
        for (phase, runtime, nth), boundary in itertools.product(
            (("switch", self.previous, 1), ("rollback", self.target, 1),
             ("withdrawal", self.target, 1), ("withdrawal", self.target, 2)),
            ("before they are listed", "after the last check"),
        ):
            with self.subTest(phase=phase, stop=nth, boundary=boundary):
                self.start_from(self.previous)
                calls: list[Path] = []
                checks: list[Callable[[], None]] = []

                def select_again(
                    stopping: Path, *, phase=phase, runtime=runtime, nth=nth, calls=calls, checks=checks,
                ) -> None:
                    if stopping != runtime or (phase == "withdrawal" and self.link.resolve() != self.other):
                        return
                    calls.append(stopping)
                    if len(calls) == nth:
                        real_terminate(runtime)
                        checks.append(self.select_elsewhere(runtime, stops=False))

                def stop(
                    stopping: Path, confirm: Callable[[], None], *, boundary=boundary, select_again=select_again,
                ) -> str | None:
                    if boundary == "before they are listed":
                        select_again(stopping)
                    return real_stop(stopping, confirm)

                def terminate(
                    stopping: Path, *, boundary=boundary, select_again=select_again, **kwargs: object,
                ) -> dict[int, bool]:
                    if boundary == "after the last check":
                        select_again(stopping)
                    return real_terminate(stopping, **kwargs)

                def restart(*args: object, phase=phase) -> str | None:
                    failure = real_restart(*args)
                    if phase == "withdrawal":
                        self.select_elsewhere(self.other, starts=False, stops=False)
                    return failure or "injected failure after start"

                with mock.patch.object(rollout, "stop_supervisors", stop), \
                     mock.patch.object(rollout.common, "terminate_supervisor_processes", terminate), \
                     mock.patch.object(rollout, "restart_with_watchdog", restart), \
                     self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
                    self.roll_out()
                checks[0]()

    def test_version_selected_again_while_it_is_withdrawn_is_left_running(self) -> None:
        self.start_from(self.previous)
        real_wait = rollout.wait_for_one_shot_exit
        checks: list[Callable[[], None]] = []

        def selected_again(runtime: Path, confirm: Callable[[], None]) -> None:
            if self.link.resolve() != self.other:
                return real_wait(runtime, confirm)
            self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
            checks.append(self.select_elsewhere(self.target))

        with mock.patch.object(rollout, "wait_for_one_shot_exit", selected_again):
            message, _ = self.roll_out_while(
                "restart_with_watchdog", partial(self.select_elsewhere, self.other, starts=False, stops=False),
            )
        self.assertIn(f"{self.target.name} was selected again meanwhile", message)
        checks[0]()

    def test_selection_made_after_the_rollback_keeps_the_stable_launcher(self) -> None:
        """An older rollout replaces the launcher first; the rollback may come before its link follows."""
        self.start_from(self.previous)
        real_recover = rollout.recover_previous_runtime

        def recover_then_link(*args: object) -> str:
            self.assertEqual(self.launcher.read_text(), "old writer\n")
            recovered = real_recover(*args)
            replace_link(self.link, self.other)
            return recovered

        with mock.patch.object(rollout, "restart_with_watchdog", return_value="injected start failure"), \
             mock.patch.object(rollout, "recover_previous_runtime", recover_then_link), \
             self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
            self.roll_out()
        self.assertEqual(self.link.resolve(), self.other)
        self.assertEqual(self.launcher.read_bytes(), rollout.status_launcher(self.link))
        self.assertEqual(rollout.common.iter_supervisor_pids(self.previous), [])

    def test_link_that_is_only_away_is_not_a_first_installation(self) -> None:
        """Another switch had retired the link when it was read, and publishes during the wait for the lock."""
        self.start_from(None)
        checks: list[Callable[[], None]] = []
        singleton = (self.orchestrator / "supervisor.lock").open("a+")
        self.addCleanup(singleton.close)

        def publish(seconds: float) -> None:
            if not checks:
                singleton.close()
                checks.append(self.select_elsewhere(self.other))
            time.sleep(seconds)

        real_snapshot = rollout.snapshot_file

        def lock_taken(path: Path) -> rollout.FileSnapshot:
            fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real_snapshot(path)

        with mock.patch.object(rollout, "snapshot_file", lock_taken), \
             mock.patch.object(rollout, "time", SimpleNamespace(monotonic=time.monotonic, sleep=publish)), \
             self.assertRaisesRegex(SystemExit, "supervisor rollout abandoned"):
            self.roll_out()
        checks[0]()

    def test_failed_start_does_not_roll_back_a_selection_made_meanwhile(self) -> None:
        """B does not start; before its rollback C, or B once more, is selected elsewhere."""
        for case, name, elsewhere in (
            ("another version", "restart_with_watchdog", self.other),
            ("the same version again", "restart_with_watchdog", self.target),
            ("the version it replaced", "restart_with_watchdog", self.previous),
            # The rollback itself has begun: B is stopped and its link is away.
            ("during the rollback", "one_shot_pids", self.other),
        ):
            with self.subTest(case):
                self.start_from(self.previous)
                rolling_back = name == "one_shot_pids"
                broken = mock.patch.object(rollout, "run_watchdog_and_prove", return_value="injected start failure")
                with broken if rolling_back else contextlib.nullcontext():
                    message, assert_left_alone = self.roll_out_while(
                        name, partial(self.select_elsewhere, elsewhere, starts=not rolling_back),
                        result=None if rolling_back else "injected failure after start",
                        when=(lambda runtime, *_: runtime == self.target and not self.link.is_symlink())
                        if rolling_back else (lambda *_: True),
                    )
                self.assertIn("supervisor rollout abandoned", message)
                self.assertRegex(message, "before that: injected (start )?failure")
                self.assertNotIn("previous supervisor", message)
                assert_left_alone()

    def test_proven_start_is_not_reported_for_a_selection_made_meanwhile(self) -> None:
        self.start_from(self.previous)
        message, assert_left_alone = self.roll_out_while(
            "restart_with_watchdog", partial(self.select_elsewhere, self.other),
        )
        self.assertIn("supervisor rollout abandoned", message)
        assert_left_alone()

    def test_second_rollout_is_refused_until_the_first_has_finished(self) -> None:
        """Whatever the first is doing, up to the recovery of the version it started from."""
        fetches: list[Path] = []

        def counting_git(repo: Path, *args: str) -> str:
            if args[:1] == ("fetch",):
                fetches.append(repo)
            return fake_git(repo, *args)

        real_restart = rollout.restart_with_watchdog

        def restart(*args: object) -> str | None:
            self.assertIsNone(real_restart(*args))
            return "injected failure after start"

        for stage, name, failing in (
            ("preparing", "protected_preflight", False),
            ("before the switch", "snapshot_file", False),
            ("link away", "require_settled_human_records", False),
            ("starting", "restart_with_watchdog", False),
            ("rolling back", "restore_file", True),
            ("recovering", "recover_previous_runtime", True),
        ):
            with self.subTest(stage):
                self.start_from(self.previous)
                fetches.clear()
                refused: list[str] = []
                real = getattr(rollout, name)

                def second(*args: object, stage=stage, real=real, refused=refused) -> object:
                    if not refused and (stage != "link away" or not self.link.is_symlink()):
                        selection = (self.link.lstat() if self.link.is_symlink() else None, self.launcher.read_bytes())
                        with self.assertRaises(SystemExit) as caught:
                            rollout.main(rollout_args(self.source, self.parent, self.link, self.status_root))
                        refused.append(str(caught.exception))
                        self.assertEqual(
                            (self.link.lstat() if self.link.is_symlink() else None, self.launcher.read_bytes()), selection,
                        )
                    return real(*args)

                with mock.patch.object(rollout, "git", counting_git), \
                     mock.patch.object(rollout, "restart_with_watchdog", restart if failing else real_restart), \
                     mock.patch.object(rollout, name, second):
                    if failing:
                        with self.assertRaisesRegex(SystemExit, "injected failure after start.*previous supervisor verified"):
                            self.roll_out()
                    else:
                        self.assertEqual(self.roll_out(), 0)
                self.assertRegex(refused[0], "refusing rollout: another rollout of .* is under way; nothing was changed")
                self.assertEqual(len(fetches), 1)
                serving = self.previous if failing else self.target
                self.assertEqual(self.link.resolve(), serving)
                for runtime in (self.previous, self.target):
                    self.assertEqual(len(rollout.common.iter_supervisor_pids(runtime)), int(runtime == serving))
        # Finished or failed, the first one leaves nothing that would refuse the next.
        self.start_from(self.previous)
        self.assertEqual(self.roll_out(), 0)

    def test_dry_run_is_possible_beside_a_rollout(self) -> None:
        with rollout.rollout_turn(self.status_root):
            self.assertEqual(self.roll_out("--dry-run"), 0)
            with self.assertRaisesRegex(SystemExit, "another rollout"):
                self.roll_out()


class SlowFirstLoopTests(SwitchOrderHarness):
    """The proof on a clock the test moves; supervisors, watchdog, lock and finished commands are real."""

    def setUp(self) -> None:
        super().setUp()
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100)
        self.waited: dict[Path, float] = {}
        self.clock_offset: float = 0.0
        self._simulated_now: Callable[[], datetime] | None = None
        self.spawn_supervisor(self.previous)

    def orders(self, runtime: Path) -> Path:
        return self.root / f"orders-{runtime.name}"

    def order(self, runtime: Path, **order: object) -> None:
        """Have the supervisor of ``runtime`` do something, and return once it has."""
        orders = self.orders(runtime)
        draft = orders.with_suffix(".draft")
        draft.write_text(json.dumps(order))
        os.replace(draft, orders)
        deadline = time.monotonic() + PATIENCE_SECONDS
        while orders.exists():
            self.assertLess(time.monotonic(), deadline, "order not carried out")
            time.sleep(0.005)

    def finish(self, runtime: Path) -> None:
        now = rollout.common.utc_now()
        self.order(runtime, record={
            "last_finished_loop_seq": 1, "last_loop_finished_at": now, "last_successful_loop_at": now,
        })

    def commands(self, runtime: Path, *, first: int = 30, last: int) -> list[tuple[int, Callable[[], None]]]:
        return [(at, partial(self.order, runtime, command=True)) for at in range(first, last + 1, 60)]

    def roll_out_slowly(
        self, plans: dict[Path, list[tuple[int, Callable[[], None]]]], **behaviour: object,
    ) -> str | None:
        """Roll out while the first loop of every runtime in ``plans`` goes on for as long as its plan says.

        A plan names what happens at which second of the wait. Returns why the
        rollout failed; ``self.waited`` tells how long each proof took.
        """
        for runtime in plans:
            self.install_runtime(
                runtime, starts=str(self.starts), orders=str(self.orders(runtime)),
                **(behaviour if runtime == self.target else {}),
            )
        real_wait = rollout.wait_for_loaded_runtime

        def wait(context: object, runtime: Path, *args: object) -> str | None:
            if runtime not in plans:
                return real_wait(context, runtime, *args)
            self.wait_until_recorded(runtime)
            plan = sorted(plans[runtime], key=lambda step: step[0])
            # Nothing changes between these, so the clock may skip some of the polls there.
            marks = sorted({
                *(step[0] for step in plan), *(at + later for at in (USUAL_DEADLINE, FINAL_DEADLINE) for later in (-1, 0, 1)),
            })
            began, elapsed = datetime.now(UTC), 0.0

            def simulated_now() -> datetime:
                return began + timedelta(seconds=elapsed + self.clock_offset)

            def sleep(seconds: float) -> None:
                nonlocal elapsed
                following = min((mark for mark in marks if mark > elapsed), default=elapsed)
                elapsed = max(elapsed + seconds, min(elapsed + 60, following))
                while plan and plan[0][0] <= elapsed:
                    plan.pop(0)[1]()

            self._simulated_now = simulated_now
            try:
                with mock.patch.object(rollout, "time", SimpleNamespace(monotonic=lambda: 5000.0 + elapsed, sleep=sleep)), \
                     mock.patch.object(
                         rollout, "datetime", SimpleNamespace(now=lambda zone: simulated_now()),
                     ), \
                     mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS", USUAL_DEADLINE), \
                     mock.patch.object(rollout, "LOADED_RUNTIME_PROOF_POLL_SECONDS", 1.0):
                    result = real_wait(context, runtime, *args)
            finally:
                self._simulated_now = None
            self.waited[runtime] = elapsed
            return result

        with mock.patch.object(rollout, "wait_for_loaded_runtime", wait):
            try:
                self.assertEqual(self.roll_out(), 0)
            except SystemExit as exc:
                return str(exc)
        return None

    def wait_until_recorded(self, runtime: Path) -> int:
        deadline = time.monotonic() + PATIENCE_SECONDS
        while True:
            pid = json.loads(self.state_file.read_text()).get("supervisor", {}).get("pid")
            if rollout.common.iter_supervisor_pids(runtime) == [pid]:
                return pid
            self.assertLess(time.monotonic(), deadline, "supervisor has not recorded itself")
            time.sleep(0.02)

    def replace_supervisor(self) -> None:
        """The supervisor dies, and the next scheduled run starts the selected version again."""
        (pid,) = rollout.common.iter_supervisor_pids(self.target)
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + PATIENCE_SECONDS
        while rollout.common.iter_supervisor_pids(self.target):
            self.assertLess(time.monotonic(), deadline, "supervisor did not die")
            time.sleep(0.02)
        self.assertNotIn(self.fire_watchdog()["new_pid"], (None, pid))
        self.wait_until_recorded(self.target)

    def spawn_rival(self) -> None:
        """Another process that is a supervisor of the target by all that can be seen, and no child of the first."""
        self.spawned.append(subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)", "./supervisor.py"], cwd=self.target,
        ))
        deadline = time.monotonic() + PATIENCE_SECONDS
        while self.spawned[-1].pid not in rollout.common.iter_supervisor_pids(self.target):
            self.assertLess(time.monotonic(), deadline, "second supervisor did not start")
            time.sleep(0.02)

    def start_over(self) -> None:
        self.stop_everything()
        self.stdout = io.StringIO()
        self.waited.clear()
        self.clock_offset = 0.0
        self._simulated_now = None
        for runtime in (self.previous, self.target):
            self.orders(runtime).unlink(missing_ok=True)
        self.install_runtime(self.previous, starts=str(self.starts))
        replace_link(self.link, self.previous)
        self.launcher.write_text("old writer\n")
        self.write_attempts()
        self.spawn_supervisor(self.previous)

    def assert_served_by_target(self, seconds: float) -> None:
        self.assertEqual(self.waited[self.target], seconds)
        (pid,) = rollout.common.iter_supervisor_pids(self.target)
        self.assertIn(f"supervisor_proven pid={pid} runtime={self.target}", self.stdout.getvalue())
        self.assertIn("rollout complete", self.stdout.getvalue())
        self.assertEqual((self.link.resolve(), self.charged()), (self.target, [pid]))

    def assert_rolled_back(self, message: str | None, expected: str) -> None:
        self.assertRegex(str(message), expected)
        self.assertIn("restored previous runtime and status launcher; previous supervisor verified", str(message))
        self.assertNotIn("rollout complete", self.stdout.getvalue())
        self.assertNotIn(f"runtime={self.target} ", self.stdout.getvalue().partition("supervisor_proven")[2])
        self.assertEqual((self.link.resolve(), self.launcher.read_text()), (self.previous, "old writer\n"))
        self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
        self.assertEqual(len(rollout.common.iter_supervisor_pids(self.previous)), 1)

    def test_first_loop_is_proven_whenever_it_is_done(self) -> None:
        for seconds in (299, 300, 301, 380, int(FINAL_DEADLINE) - 1):
            with self.subTest(seconds):
                self.start_over()
                plan = [*self.commands(self.target, last=seconds - 1), (seconds, partial(self.finish, self.target))]
                self.assertIsNone(self.roll_out_slowly({self.target: plan}))
                self.assert_served_by_target(seconds)

    def test_first_loop_without_progress_gets_no_longer(self) -> None:
        for case, last_command, waited in (
            ("none at all", None, USUAL_DEADLINE),
            ("stopped long ago", 30, USUAL_DEADLINE),
            ("stopped lately", 270, 270 + STALL),
        ):
            with self.subTest(case):
                self.start_over()
                plan = self.commands(self.target, last=last_command) if last_command else []
                # A clock mark only: that second is polled, and nothing happens in it.
                plan.append((int(waited), lambda: None))
                message = self.roll_out_slowly({self.target: plan})
                self.assert_rolled_back(message, "has not completed a loop: lifecycle=running; its first loop shows no progress")
                self.assertEqual(self.waited[self.target], waited)

    def test_first_loop_that_goes_on_forever_ends_at_the_final_deadline(self) -> None:
        self.assertLess(FINAL_DEADLINE, rollout.supervisor_watchdog.watchdog_settings({})["heartbeat_stale_seconds"])
        message = self.roll_out_slowly({self.target: self.commands(self.target, last=2000)})
        self.assert_rolled_back(message, "timed out: supervisor .* has not completed a loop: lifecycle=running after 840s")
        self.assertEqual(self.waited[self.target], FINAL_DEADLINE)

    def recover(self) -> None:
        """All is as it should be again, and the first loop is done."""
        now = rollout.supervisor_watchdog.isoformat_utc(
            self._simulated_now() if self._simulated_now is not None else datetime.now(UTC)
        )
        self.order(self.target, flock=fcntl.LOCK_EX | fcntl.LOCK_NB, record={
            "loaded_code_sha": SHA, "loaded_config_digest": rollout.config_digest(self.config_file),
            "lifecycle": "running", "last_heartbeat_at": now, "last_loop_error": None,
            "last_finished_loop_seq": 1, "last_loop_finished_at": now, "last_successful_loop_at": now,
        })

    def assert_ends_the_longer_wait(self, *cases: tuple[str, int, Callable[[], object] | dict[str, object], str]) -> None:
        """Once the usual deadline has passed, what is over a second later counts all the same."""
        for case, at, change, expected in cases:
            with self.subTest(case, at=at):
                self.start_over()
                happens = partial(self.order, self.target, **change) if isinstance(change, dict) else change
                plan = [*self.commands(self.target, last=2000), (at, happens)]
                if at >= USUAL_DEADLINE:
                    plan.append((at + 1, self.recover))
                self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), expected)
                self.assertEqual(self.waited[self.target], max(at, USUAL_DEADLINE))

    def test_lost_identity_ends_the_longer_wait(self) -> None:
        self.assert_ends_the_longer_wait(
            ("code", 320, {"record": {"loaded_code_sha": "2" * 40}}, "loaded code"),
            ("code", 290, {"record": {"loaded_code_sha": "2" * 40}}, "loaded code"),
            ("config", 320, {"record": {"loaded_config_digest": "0" * 16}}, "loaded config"),
            ("lock", 300, {"flock": fcntl.LOCK_UN}, "lock_held=False"),
            ("lock", 320, {"flock": fcntl.LOCK_UN}, "lock_held=False"),
            ("second supervisor", 320, self.spawn_rival, "expected only supervisor"),
        )

    def test_first_loop_that_failed_or_went_quiet_ends_the_longer_wait(self) -> None:
        long_ago = rollout.supervisor_watchdog.isoformat_utc(datetime.now(UTC) - timedelta(seconds=1000))
        failed = {"last_loop_error": "RuntimeError: injected", "last_loop_finished_at": long_ago}

        def go_quiet() -> None:
            self.clock_offset = 1000.0

        self.assert_ends_the_longer_wait(
            ("heartbeat", 300, go_quiet, "stale_heartbeat"),
            ("heartbeat", 320, go_quiet, "stale_heartbeat"),
            ("failed", 320, {"record": {**failed, "lifecycle": "degraded"}}, "last_loop_error=RuntimeError: injected"),
            ("next loop after it", 290, {"record": failed}, "last_loop_error=RuntimeError: injected"),
            ("stopping", 320, {"record": {"lifecycle": "stopping"}}, "lifecycle=stopping"),
        )

    def test_unreadable_state_ends_the_longer_wait(self) -> None:
        real_load = rollout.supervisor_watchdog.load_runtime_state_file
        unreadable: list[str] = []

        def load(config: dict[str, object]) -> tuple[dict[str, object], str | None]:
            return ({}, unreadable.pop()) if unreadable else real_load(config)

        with mock.patch.object(rollout.supervisor_watchdog, "load_runtime_state_file", load):
            self.assert_ends_the_longer_wait(
                ("state", 320, lambda: unreadable.append("OSError: injected"), "runtime state unreadable: OSError: injected"),
            )

    def test_failure_that_comes_and_goes_does_not_reach_the_final_deadline(self) -> None:
        plan = self.commands(self.target, last=2000)
        for at in range(296, 330, 2):
            plan += [
                (at, partial(self.order, self.target, flock=fcntl.LOCK_UN)),
                (at + 1, partial(self.order, self.target, flock=fcntl.LOCK_EX | fcntl.LOCK_NB)),
            ]
        self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), "lock_held=False")
        self.assertEqual(self.waited[self.target], USUAL_DEADLINE)

    def test_shorter_heartbeat_limit_ends_the_longer_wait_first(self) -> None:
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100, heartbeat_stale_seconds=400)
        self.start_over()
        plan = [*self.commands(self.target, last=2000), *((at, lambda: None) for at in range(395, 410))]
        self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), "stale_heartbeat")
        # The heartbeat is as old as the supervisor, which started a little before the wait.
        self.assertTrue(395 <= self.waited[self.target] <= 402, self.waited)

    def test_first_loop_whose_stages_report_outlasts_the_heartbeat_limit(self) -> None:
        self.write_config(max_restarts_per_window=100, max_restarts_per_hour=100, heartbeat_stale_seconds=400)

        def stage_done() -> None:
            now = rollout.supervisor_watchdog.isoformat_utc(self._simulated_now())
            self.order(self.target, record={"last_heartbeat_at": now})

        for case, stages, waited in (("681s", (110, 291, 401, 529, 639), 681), ("none since 291", (110, 291), None)):
            with self.subTest(case):
                self.start_over()
                plan = [*self.commands(self.target, last=2000 if waited is None else 680), *((at, stage_done) for at in stages)]
                plan += [(at, lambda: None) for at in ((401, 402) if waited else range(685, 700))]
                if waited:
                    plan.append((waited, partial(self.finish, self.target)))
                message = self.roll_out_slowly({self.target: plan})
                if waited:
                    self.assertIsNone(message)
                    self.assert_served_by_target(waited)
                else:
                    self.assert_rolled_back(message, "stale_heartbeat")
                    self.assertTrue(690 <= self.waited[self.target] <= 693, self.waited)

    def test_supervisor_that_is_only_starting_gets_no_longer(self) -> None:
        starting = {"lifecycle": "starting", "last_loop_started_at": None}
        plan = [(1, partial(self.order, self.target, record=starting)), *self.commands(self.target, last=2000)]
        self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), "timed out: .*lifecycle=starting")
        self.assertEqual(self.waited[self.target], USUAL_DEADLINE)

    def test_commands_from_before_the_first_loop_are_no_progress_of_it(self) -> None:
        starting = {"lifecycle": "starting", "last_loop_started_at": None}
        looping = {"lifecycle": "running", "last_loop_started_at": rollout.common.utc_now()}
        plan = [
            (1, partial(self.order, self.target, record=starting)),
            (150, partial(self.order, self.target, command=True)),
            (290, partial(self.order, self.target, command=True, record=looping)),
        ]
        self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), "its first loop shows no progress")
        self.assertEqual(self.waited[self.target], USUAL_DEADLINE)

    def test_progress_that_cannot_be_read_is_none(self) -> None:
        real_mark = rollout.common.finished_commands_mark
        hidden: set[str] = set()
        for case, unread, last_command, waited, expected in (
            ("never", (0, 2000), 2000, USUAL_DEADLINE, "progress of its first loop cannot be read"),
            ("no longer", (250, 2000), 2000, USUAL_DEADLINE, "progress of its first loop cannot be read"),
            ("no longer, late", (320, 2000), 2000, 320, "progress of its first loop cannot be read"),
            ("for a while, none since", (250, 260), 210, USUAL_DEADLINE, "its first loop shows no progress"),
            ("for a while, more since", (200, 260), 379, 380, None),
        ):
            with self.subTest(case):
                self.start_over()
                hidden.clear()
                if not unread[0]:
                    hidden.add("yes")
                plan = [
                    *self.commands(self.target, last=last_command), (unread[0], partial(hidden.add, "yes")),
                    (unread[1], hidden.clear), (380, partial(self.finish, self.target)),
                ]
                with mock.patch.object(rollout.common, "finished_commands_mark", lambda pid: None if hidden else real_mark(pid)):
                    message = self.roll_out_slowly({self.target: plan})
                if expected:
                    self.assert_rolled_back(message, expected)
                    self.assertEqual(self.waited[self.target], waited)
                else:
                    self.assertIsNone(message)
                    self.assert_served_by_target(waited)

    def test_command_being_started_does_not_end_the_longer_wait(self) -> None:
        """Until it executes its program it carries the command line of its supervisor."""
        plan = [
            *self.commands(self.target, last=379), (320, partial(self.order, self.target, fork=True)),
            (322, partial(self.order, self.target, reap=True)), (380, partial(self.finish, self.target)),
        ]
        self.assertIsNone(self.roll_out_slowly({self.target: plan}))
        self.assert_served_by_target(380)

    def test_supervisor_with_a_child_like_itself_is_never_proven(self) -> None:
        plan = [
            *self.commands(self.target, last=2000), (320, partial(self.order, self.target, fork=True)),
            (380, partial(self.finish, self.target)),
        ]
        self.assert_rolled_back(self.roll_out_slowly({self.target: plan}), "is not alone yet: .* after 840s")
        self.assertEqual(self.waited[self.target], FINAL_DEADLINE)

    def test_command_started_while_listed_does_not_end_the_longer_wait(self) -> None:
        """By the time it is looked at, it runs its own program or is gone."""
        real_list = rollout.common.iter_supervisor_pids
        odd: list[int] = []

        def listing(runtime: Path) -> list[int]:
            return [*real_list(runtime), *([odd.pop()] if odd and runtime == self.target else [])]

        plan = [
            *self.commands(self.target, last=379), (320, lambda: odd.append(1)), (330, lambda: odd.append(2**22 + 1)),
            (380, partial(self.finish, self.target)),
        ]
        with mock.patch.object(rollout.common, "iter_supervisor_pids", listing):
            self.assertIsNone(self.roll_out_slowly({self.target: plan}))
        self.assertEqual(odd, [])
        self.assert_served_by_target(380)

    def fire_watchdog_at_simulated_clock(self) -> dict[str, object]:
        """Run the real scheduled watchdog subprocess with its clock shifted to ``self._simulated_now()``."""
        self.assertIsNotNone(self._simulated_now)
        offset_seconds = max(0.0, (self._simulated_now() - datetime.now(UTC)).total_seconds())
        clock_dir = self.root / "watchdog-clock"
        clock_dir.mkdir(exist_ok=True)
        (clock_dir / "sitecustomize.py").write_text(
            "import datetime as _dt, os as _os, time as _time\n"
            "_offset = float(_os.environ.get('ODP_TEST_WATCHDOG_CLOCK_OFFSET_SECONDS', '0'))\n"
            "if _offset:\n"
            "    _real_dt = _dt.datetime\n"
            "    _delta = _dt.timedelta(seconds=_offset)\n"
            "    class _ShiftedDatetime(_real_dt):\n"
            "        @classmethod\n"
            "        def now(cls, tz=None):\n"
            "            return _real_dt.now(tz) + _delta\n"
            "    _dt.datetime = _ShiftedDatetime\n"
            "    _real_clock_gettime = _time.clock_gettime\n"
            "    _boottime = getattr(_time, 'CLOCK_BOOTTIME', None)\n"
            "    def _shifted_clock_gettime(clk_id):\n"
            "        value = _real_clock_gettime(clk_id)\n"
            "        return value + _offset if _boottime is not None and clk_id == _boottime else value\n"
            "    _time.clock_gettime = _shifted_clock_gettime\n",
            encoding="utf-8",
        )
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        pythonpath = f"{clock_dir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(clock_dir)
        return self.fire_watchdog(
            env_extra={
                "PYTHONPATH": pythonpath,
                "ODP_TEST_WATCHDOG_CLOCK_OFFSET_SECONDS": f"{offset_seconds:.6f}",
            }
        )

    def test_scheduled_run_leaves_a_slow_first_loop_alone(self) -> None:
        decisions: list[dict[str, object]] = []

        def scheduled_run() -> None:
            stamped_before = json.loads(self.state_file.read_text())["supervisor"]["last_heartbeat_at"]
            decisions.append(self.fire_watchdog_at_simulated_clock())
            self.assertEqual(
                json.loads(self.state_file.read_text())["supervisor"]["last_heartbeat_at"],
                stamped_before,
            )

        plan = [
            *self.commands(self.target, last=379), (340, scheduled_run), (380, partial(self.finish, self.target)),
        ]
        self.assertIsNone(self.roll_out_slowly({self.target: plan}))
        self.assertEqual([(decision["reason"], decision["new_pid"]) for decision in decisions], [("supervisor_healthy", None)])
        age = decisions[0]["heartbeat_age_seconds"]
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 338.0)
        self.assertLessEqual(age, 345.0)
        self.assert_served_by_target(380)

    def test_scheduled_start_that_takes_over_early_is_given_its_first_loop(self) -> None:
        plan = [
            (100, self.replace_supervisor), *self.commands(self.target, last=379), (380, partial(self.finish, self.target)),
        ]
        self.assertIsNone(self.roll_out_slowly({self.target: plan}))
        (pid,) = rollout.common.iter_supervisor_pids(self.target)
        self.assertEqual(self.waited[self.target], 380)
        self.assertIn(f"supervisor_proven pid={pid} ", self.stdout.getvalue())
        self.assertIn(pid, self.charged())

    def test_supervisor_replaced_during_the_longer_wait_is_rolled_back(self) -> None:
        """Whatever its successor has done by then; both starts count, each of them once."""
        for case, at, then in (
            ("first loop under way", 320, lambda: None),
            ("at the usual deadline", 300, partial(self.finish, self.target)),
            ("first loop done", 320, partial(self.finish, self.target)),
            ("two of them", 320, self.spawn_rival),
        ):
            with self.subTest(case, at=at):
                self.start_over()
                started: list[int] = []

                def replaced(then: Callable[[], object] = then, started: list[int] = started) -> None:
                    started.extend(rollout.common.iter_supervisor_pids(self.target))
                    self.replace_supervisor()
                    started.extend(rollout.common.iter_supervisor_pids(self.target))
                    then()

                plan = [*self.commands(self.target, last=2000), (at, replaced)]
                message = self.roll_out_slowly({self.target: plan})
                self.assert_rolled_back(message, f"supervisor {started[0]} exited: ")
                self.assertEqual(self.waited[self.target], at)
                (restored,) = rollout.common.iter_supervisor_pids(self.previous)
                self.assertEqual(sorted(self.charged()), sorted([*started, restored]))

    def test_selection_lost_during_the_longer_wait_is_left_alone(self) -> None:
        plan = [*self.commands(self.target, last=2000), (320, lambda: replace_link(self.link, self.other))]
        message = self.roll_out_slowly({self.target: plan})
        self.assertIn("supervisor rollout abandoned", str(message))
        self.assertIn("was stopped again", str(message))
        self.assertEqual((self.link.resolve(), self.charged()), (self.other, []))
        for runtime in (self.previous, self.target):
            self.assertEqual(rollout.common.iter_supervisor_pids(runtime), [])

    def test_recovery_waits_for_a_slow_first_loop_as_well(self) -> None:
        for case, plan, waited, seconds, expected in (
            ("done", 380, USUAL_DEADLINE, 380, "previous supervisor verified"),
            ("never done", 2000, USUAL_DEADLINE, FINAL_DEADLINE, "previous supervisor NOT verified: timed out"),
        ):
            with self.subTest(case):
                self.start_over()
                recovery = [*self.commands(self.previous, last=plan - 1), (plan, partial(self.finish, self.previous))]
                message = self.roll_out_slowly({self.target: [], self.previous: recovery}, sha="2" * 40)
                self.assertRegex(str(message), f"loaded code.*restored previous runtime and status launcher; {expected}")
                self.assertEqual(self.waited, {self.target: waited, self.previous: seconds})
                self.assertEqual(self.link.resolve(), self.previous)
                self.assertEqual(rollout.common.iter_supervisor_pids(self.target), [])
                self.assertEqual(len(rollout.common.iter_supervisor_pids(self.previous)), 1)

    def test_only_a_command_that_finished_moves_the_mark(self) -> None:
        mark = partial(rollout.common.finished_commands_mark, os.getpid())
        before = mark()
        self.assertIsNotNone(before)
        child = subprocess.Popen(["sleep", "600"])
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                child.wait(timeout=0.3)
            sum(range(200_000))
            self.assertEqual(mark(), before)
        finally:
            child.kill()
            child.wait()
        self.assertNotEqual(mark(), before)
        self.assertIsNone(rollout.common.finished_commands_mark(2**22 + 1))

    def test_process_record_is_read_after_the_command_name_or_not_at_all(self) -> None:
        for record, expected in (
            ("7 (a) b (c)) S 1 2 3 4 5 6 7 41 9", 41),
            ("7 (python3) S 1 2 3 4 5 6 7 0 9", 0),
            ("7 python3 S 1 2 3 4 5 6 7 41 9", None),
            ("7 (python3) S 1 2 3 4 5 6 7 -1 9", None),
            ("7 (python3) S 1 2 3 4 5 6 7 many 9", None),
            ("7 (python3) S 1 2", None),
            ("", None),
        ):
            with self.subTest(record), mock.patch.object(rollout.Path, "read_text", return_value=record):
                self.assertEqual(rollout.common.finished_commands_mark(7), expected)


class ProtectedRolloutPreflightTests(unittest.TestCase):
    """Judge the target from metadata before any runtime checkout exists."""

    PROFILE = b"profile odayplus-bwrap /usr/bin/bwrap flags=(unconfined) {\n  userns,\n}\n"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Keep host git config (e.g. a CI runner's global LFS filter) out of the fixtures.
        (self.root / "gitconfig").touch()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.source = self.root / "source"
        self.source.mkdir()
        self._git("init", "-q", "-b", "dev")
        self._git("config", "user.email", "t@example.invalid")
        self._git("config", "user.name", "T")
        (self.source / ".orchestrator" / "profiles").mkdir(parents=True)
        (self.source / ".orchestrator" / "profiles" / "bwrap").write_bytes(self.PROFILE)
        self._git("add", ".")
        self._git("commit", "-q", "-m", "runtime")
        self.target_sha = self._git("rev-parse", "HEAD")
        self.installed = self.root / "installed-bwrap"
        self.installed.write_bytes(self.PROFILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, *args: str, stdin: str | None = None) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.source, input=stdin, capture_output=True, text=True, check=True
        ).stdout.strip()

    def test_board_protection_is_the_restrictive_union(self) -> None:
        status_root = self.root / "status"
        status_root.mkdir()
        self.assertEqual(rollout.recorded_protected_paths(status_root), ())
        (status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "A", "protected_paths": ["guarded/zone"]}, {"id": "B"}]}), encoding="utf-8"
        )
        self.assertEqual(rollout.recorded_protected_paths(status_root), ("guarded/zone",))
        (status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "A", "protected_paths": "guarded/zone"}]}), encoding="utf-8"
        )
        with self.assertRaisesRegex(SystemExit, "unusable protected_paths"):
            rollout.recorded_protected_paths(status_root)

    def test_runtime_excludes_the_recorded_task_file_before_materializing(self) -> None:
        held = "guarded/held.py"
        (self.source / held).parent.mkdir()
        (self.source / held).write_text("synthetic fixture only\n", encoding="utf-8")
        self._git("add", held)
        self._git("commit", "-q", "-m", "synthetic tracked file")
        self.target_sha = self._git("rev-parse", "HEAD")
        target, link, previous, status_root, _ = self._existing_target_rollout()
        (status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "A", "protected_paths": [held]}]}), encoding="utf-8",
        )

        with mock.patch.object(rollout, "git", side_effect=AssertionError("status read before freeze check")):
            self.assertFalse(rollout.clean(self.source, frozen_paths=(held,)))

        source = self.root / "release-source"
        rollout.add_runtime_worktree(self.source, source, "release-source", self.target_sha, frozen_paths=(held,))
        args = rollout_args(source, target.parent, link, status_root)
        args.extend(("--installed-bwrap-profile", str(self.installed)))
        outcome, _commands = self._main_until_first_mutation(args, target)

        self.assertNotIsInstance(outcome, SystemExit, outcome)
        self.assertFalse((target / held).exists())
        self.assertEqual(rollout.git(target, "ls-files", "-t", "--", held), f"S {held}")
        self.assertEqual((target / rollout.BWRAP_PROFILE_ARTIFACT).read_bytes(), self.PROFILE)
        self.assertEqual(link.resolve(), previous.resolve())

        outcome, _commands = self._main_until_first_mutation(args, target)
        self.assertNotIsInstance(outcome, SystemExit, outcome)
        self.assertFalse((target / held).exists())
        self.assertEqual(rollout.git(target, "ls-files", "-t", "--", held), f"S {held}")

        with mock.patch.object(rollout, "recorded_protected_paths", side_effect=[
            (held,), (held,), (held, "guarded/new.py"),
        ]):
            outcome, _commands = self._main_until_first_mutation(args, target)
        self.assertIsInstance(outcome, SystemExit)
        self.assertIn("canonical protected paths changed before runtime switch", str(outcome))
        self.assertEqual(link.resolve(), previous.resolve())

    def test_matching_reviewed_profile_and_safe_target_pass(self) -> None:
        rollout.protected_preflight(self.source, self.target_sha, ("guarded/zone",), self.installed)
        rollout.protected_preflight(self.source, self.target_sha, (), self.root / "absent")

    def test_profile_drift_or_absence_refuses_without_installing(self) -> None:
        self.installed.write_bytes(b"something else\n")
        with self.assertRaisesRegex(SystemExit, "differs from reviewed"):
            rollout.protected_preflight(self.source, self.target_sha, ("guarded/zone",), self.installed)
        self.assertEqual(self.installed.read_bytes(), b"something else\n")
        with self.assertRaisesRegex(SystemExit, "installed at"):
            rollout.protected_preflight(self.source, self.target_sha, ("guarded/zone",), self.root / "absent")

    def test_forbidden_target_refuses_from_metadata(self) -> None:
        blob = self._git("hash-object", "-w", "--stdin", stdin="elsewhere")
        listing = self._git("ls-tree", self.target_sha)
        tree = self._git("mktree", stdin=f"{listing}\n120000 blob {blob}\tguarded\n")
        escape = self._git("commit-tree", tree, "-p", self.target_sha, "-m", "escape")
        with self.assertRaisesRegex(SystemExit, "ancestor_escape"):
            rollout.protected_preflight(self.source, escape, ("guarded/zone",), self.installed)

    def test_runtime_worktree_is_registered_without_checkout_then_proven(self) -> None:
        target = self.root / "runtime"
        commands: list[tuple[str, ...]] = []
        real_git = rollout.git

        def recording_git(repo: Path, *args: str) -> str:
            commands.append(args)
            return real_git(repo, *args)

        with mock.patch.object(rollout, "git", recording_git):
            rollout.add_runtime_worktree(self.source, target, "runtime-live-x", self.target_sha)

        self.assertIn("--no-checkout", commands[0])
        self.assertEqual(commands[-1][:2], ("read-tree", "--reset"))
        self.assertEqual(real_git(target, "rev-parse", "HEAD"), self.target_sha)
        self.assertEqual((target / ".orchestrator" / "profiles" / "bwrap").read_bytes(), self.PROFILE)
        self.assertTrue(rollout.clean(target))

    # --- the shared protected body domain, on the original rollout path

    DOMAIN_COPY = "archive/untracked/vault/copies/body.py.txt"

    def _enter_body_domain(self) -> None:
        for patcher in (
            mock.patch.object(rollout.worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("vault/copies",)),
            mock.patch.object(rollout.worktree_cleanliness, "PROTECTED_BODY_NAMES", ("synthetic_asset.py",)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.source / self.DOMAIN_COPY).parent.mkdir(parents=True)
        (self.source / self.DOMAIN_COPY).write_text("synthetic archived copy\n", encoding="utf-8")
        self._git("add", self.DOMAIN_COPY)
        self._git("commit", "-q", "-m", "archive a synthetic copy")
        self.target_sha = self._git("rev-parse", "HEAD")

    def test_runtime_excludes_the_body_domain_before_materializing_it(self) -> None:
        self._enter_body_domain()
        target = self.root / "runtime"
        order: list[str] = []
        real_install = rollout.worktree_cleanliness.install_protected_body_sparse
        real_git = rollout.git

        def recording_install(path: Path, *a: object, **kw: object) -> str | None:
            order.append("exclude")
            return real_install(path, *a, **kw)

        def recording_git(repo: Path, *args: str) -> str:
            if args[:1] == ("read-tree",):
                order.append("materialize")
            return real_git(repo, *args)

        with mock.patch.object(rollout.worktree_cleanliness, "install_protected_body_sparse", recording_install), \
             mock.patch.object(rollout, "git", recording_git):
            rollout.add_runtime_worktree(self.source, target, "runtime-live-dom", self.target_sha)

        self.assertEqual(order, ["exclude", "materialize"])
        self.assertFalse(os.path.lexists(target / self.DOMAIN_COPY))
        self.assertEqual((target / ".orchestrator" / "profiles" / "bwrap").read_bytes(), self.PROFILE)
        self.assertEqual(real_git(target, "ls-files", "-t", "--", self.DOMAIN_COPY).split()[0], "S")
        self.assertEqual(real_git(target, "rev-parse", "HEAD"), self.target_sha)
        self.assertEqual(real_git(target, "symbolic-ref", "--quiet", "HEAD"), "refs/heads/runtime-live-dom")
        self.assertTrue(rollout.clean(target))

    def test_runtime_excludes_entries_named_by_the_prefix_itself(self) -> None:
        """A regular file tracked at the prefix path, at the root and nested; empty, metadata only."""
        self._enter_body_domain()
        for name in ("vault/copies", "archive/vault/copies"):
            (self.source / name).parent.mkdir(parents=True, exist_ok=True)
            (self.source / name).touch()
            self._git("add", name)
        self._git("commit", "-q", "-m", "track generic files at the prefix path")
        self.target_sha = self._git("rev-parse", "HEAD")
        self.assertTrue(all(rollout.worktree_cleanliness.in_protected_body_domain(n) for n in ("vault/copies", "archive/vault/copies")))
        target = self.root / "runtime"

        rollout.add_runtime_worktree(self.source, target, "runtime-live-exact", self.target_sha)

        for name in ("vault/copies", "archive/vault/copies", self.DOMAIN_COPY):
            with self.subTest(path=name):
                self.assertFalse(os.path.lexists(target / name))
                self.assertEqual(rollout.git(target, "ls-files", "-t", "--", name).split()[0], "S")
        self.assertEqual((target / ".orchestrator" / "profiles" / "bwrap").read_bytes(), self.PROFILE)
        self.assertIsNone(rollout.worktree_cleanliness.protected_body_checkout_refusal(target, require_sparse=True))
        self.assertTrue(rollout.clean(target))

    def test_runtime_keeps_every_denied_name_spelling_out_before_materializing(self) -> None:
        """POSIX Git keeps a backslash inside one name, where the domain reads a separator.

        Original entry from a sparse source that passes the shared proof and ``clean``;
        generic empty blobs staged from index metadata only, so no source body exists.
        Ordinary slash descendant and exact-prefix entries are the excluded controls,
        sibling names the materialized ones.
        """
        wc = rollout.worktree_cleanliness
        for patcher in (
            mock.patch.object(wc, "PROTECTED_BODY_PREFIXES", ("guarded/zone",)),
            mock.patch.object(wc, "PROTECTED_BODY_NAMES", ("synthetic_asset.py",)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        excluded = (
            "archive/guarded/zone/body.txt",
            "other/guarded/zone",
            "archive/guarded\\zone/body.txt",
            "archive\\guarded/zone/body.txt",
            "dotted\\.\\guarded\\zone",
            "named\\synthetic_asset.py.txt",
        )
        materialized = ("archive/guarded/zonex/body.txt", "other/guarded/sibling.txt", "keep.txt")
        source = self.root / "spelling-source"
        source.mkdir()

        def staged(*args: str, stdin: bytes | None = None) -> str:
            return subprocess.run(
                ["git", *args], cwd=source, input=stdin, capture_output=True, check=True
            ).stdout.decode().strip()

        staged("init", "--quiet")
        self.assertIsNone(wc.install_protected_body_sparse(source))
        empty = staged("hash-object", "-w", "--stdin", stdin=b"")
        for name in (*excluded, *materialized):
            staged("update-index", "--add", "--cacheinfo", f"100644,{empty},{name}")
        sha = staged(
            "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
            "commit-tree", staged("write-tree"), stdin=b"synthetic spellings\n",
        )
        staged("update-ref", "HEAD", sha)
        staged("update-index", "--skip-worktree", "--", *excluded, *materialized)
        self.assertTrue(all(wc.in_protected_body_domain(name) for name in excluded))
        self.assertFalse(any(wc.in_protected_body_domain(name) for name in materialized))
        self.assertIsNone(wc.protected_body_checkout_refusal(source, require_sparse=True))
        self.assertTrue(rollout.clean(source))
        target = self.root / "spelling-runtime"

        rollout.add_runtime_worktree(source, target, "runtime-live-spelling", sha)

        flags = dict(
            (record[2:], record[0]) for record in rollout.git(target, "ls-files", "-t", "-z").split("\0") if record
        )
        for name in excluded:
            with self.subTest(path=name):
                self.assertEqual(flags[name], "S")
                self.assertFalse(os.path.lexists(target / name))
        for name in materialized:
            with self.subTest(path=name):
                self.assertEqual(flags[name], "H")
                self.assertTrue((target / name).is_file())
        self.assertIsNone(wc.protected_body_checkout_refusal(target, require_sparse=True))
        self.assertTrue(rollout.clean(target))

    def test_source_holding_a_body_copy_is_never_clean_and_never_status_read(self) -> None:
        self._enter_body_domain()
        self.assertTrue((self.source / self.DOMAIN_COPY).is_file())
        commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(args, *a, **kw):
            commands.append(list(args))
            return real_run(args, *a, **kw)

        with mock.patch("subprocess.run", side_effect=recording_run):
            self.assertFalse(rollout.clean(self.source))
        self.assertFalse([command for command in commands if "status" in command])
        self.assertTrue((self.source / self.DOMAIN_COPY).is_file(), "refusal never deletes the copy")

    def test_untracked_or_drifted_domain_entries_keep_source_and_reused_target_unclean(self) -> None:
        """HEAD/index union and untracked names, on the source and on a reused runtime."""
        self._enter_body_domain()
        target = self.root / "runtime"
        rollout.add_runtime_worktree(self.source, target, "runtime-live-dom", self.target_sha)
        self.assertTrue(rollout.clean(target))
        real_run = subprocess.run

        def refused_without_status(repo: Path) -> None:
            commands: list[list[str]] = []

            def recording_run(args, *a, **kw):
                commands.append(list(args))
                return real_run(args, *a, **kw)

            with mock.patch("subprocess.run", side_effect=recording_run):
                self.assertFalse(rollout.clean(repo))
            self.assertFalse([command for command in commands if "status" in command])
            self.assertFalse([command for command in commands if any(f.startswith("--exclude") for f in command)])

        # Reused target: an untracked .gitignore inside the domain that status would open.
        ignore = target / "other" / "vault" / "copies" / ".gitignore"
        ignore.parent.mkdir(parents=True)
        ignore.write_text("hidden.ban\n", encoding="utf-8")
        (ignore.parent / "hidden.ban").write_text("synthetic ignored\n", encoding="utf-8")
        refused_without_status(target)
        self.assertIn("untracked domain content", rollout.worktree_cleanliness.protected_body_checkout_refusal(target))
        shutil.rmtree(target / "other")
        self.assertTrue(rollout.clean(target))

        # Reused target: the archived copy dropped from the index while its body is back.
        rollout.git(target, "update-index", "--force-remove", self.DOMAIN_COPY)
        (target / self.DOMAIN_COPY).parent.mkdir(parents=True, exist_ok=True)
        (target / self.DOMAIN_COPY).write_text("synthetic leftover\n", encoding="utf-8")
        refused_without_status(target)
        self.assertIn("in HEAD but not in the index", rollout.worktree_cleanliness.protected_body_checkout_refusal(target))

        # Source: an untracked domain entry beside an otherwise unremarkable checkout.
        self._git("rm", "-q", "--cached", self.DOMAIN_COPY)
        self._git("commit", "-q", "-m", "drop the synthetic copy from the tree")
        self.assertTrue((self.source / self.DOMAIN_COPY).is_file())
        refused_without_status(self.source)
        self.assertIn("untracked domain content", rollout.worktree_cleanliness.protected_body_checkout_refusal(self.source))

    def test_failed_exclusion_or_proof_stops_before_or_after_materializing(self) -> None:
        self._enter_body_domain()
        with mock.patch.object(rollout.worktree_cleanliness, "install_protected_body_sparse", return_value="sparse_exclusion_failed: x"):
            with self.assertRaisesRegex(RuntimeError, "protected body exclusion failed"):
                rollout.add_runtime_worktree(self.source, self.root / "runtime-a", "runtime-live-a", self.target_sha)
        self.assertFalse((self.root / "runtime-a" / "README").exists())
        self.assertFalse((self.root / "runtime-a" / ".orchestrator").exists(), "nothing was materialized")
        with mock.patch.object(rollout.worktree_cleanliness, "protected_body_checkout_refusal", return_value="protected_body_present: x"):
            with self.assertRaisesRegex(RuntimeError, "materialized protected body domain"):
                rollout.add_runtime_worktree(self.source, self.root / "runtime-b", "runtime-live-b", self.target_sha)

    def test_source_with_unreadable_metadata_refuses_before_any_fetch(self) -> None:
        main_root = self.root / "main"
        main_root.mkdir()
        source, parent, _target, _previous, link, status_root = prepare_rollout(main_root)
        calls: list[tuple[str, ...]] = []

        def tracking_git(repo: Path, *args: str) -> str:
            calls.append(args)
            return fake_git(repo, *args)

        with mock.patch.object(rollout, "git", tracking_git):
            with self.assertRaisesRegex(SystemExit, "dirty source checkout"):
                rollout.main(rollout_args(source, parent, link, status_root))
        self.assertEqual(calls, [])

    def test_main_refuses_before_preparing_any_runtime(self) -> None:
        main_root = self.root / "main"
        main_root.mkdir()
        source, parent, target, _previous, link, status_root = prepare_rollout(main_root)
        target.rmdir()
        (status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "A", "protected_paths": ["guarded/zone"]}]}), encoding="utf-8"
        )
        calls: list[tuple[str, ...]] = []

        def tracking_git(repo: Path, *args: str) -> str:
            calls.append(args)
            return fake_git(repo, *args)

        with mock.patch.object(rollout, "git", tracking_git), \
             mock.patch.object(rollout, "clean", return_value=True) as clean, \
             mock.patch.object(rollout, "protected_preflight", side_effect=SystemExit("refusing rollout: drift")) as gate:
            with self.assertRaisesRegex(SystemExit, "refusing rollout"):
                rollout.main(rollout_args(source, parent, link, status_root))

        self.assertEqual(gate.call_args.args[2], ("guarded/zone",))
        clean.assert_called_once_with(source, frozen_paths=("guarded/zone",))
        self.assertFalse(any(call[:1] == ("worktree",) for call in calls))
        self.assertFalse(target.exists())

    # --- existing target repository identity, through the real entry and real Git

    def _existing_target_rollout(self) -> tuple[Path, Path, Path, Path, list[str]]:
        """A source exactly at origin/dev and the runtime slot main would reuse."""
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], capture_output=True, check=True)
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-q", "origin", "dev")
        self._git("fetch", "-q", "origin")
        parent = self.root / "runtimes"
        parent.mkdir()
        previous = self.root / "previous"
        previous.mkdir()
        link = self.root / "runtime-current"
        link.symlink_to(previous)
        status_root = self.root / "status"
        (status_root / "scripts").mkdir(parents=True)
        (status_root / ".orchestrator").mkdir()
        (status_root / ".orchestrator" / "config.json").write_text(json.dumps({
            "paths": {
                "state_file": ".orchestrator/state.json",
                "status_file": "ai-status.json",
                "activity_log": ".orchestrator/activity.jsonl",
            },
            "watchdog": ANY_HOST,
        }) + "\n")
        (status_root / "scripts" / "ai-status.sh").write_text("old writer\n")
        short = self.target_sha[:12]
        target = parent / f"oday-plus-supervisor-runtime-{short}"
        args = rollout_args(self.source, parent, link, status_root)
        return target, link, previous, status_root, args

    def _main_until_first_mutation(self, args: list[str], target: Path) -> tuple[BaseException, list[list[str]]]:
        """Run the real main; stop it at the launcher snapshot that precedes the switch."""
        target_commands: list[list[str]] = []
        real_run = subprocess.run

        def recording_run(command, *a, **kw):
            cwd = kw.get("cwd")
            if cwd is not None and Path(cwd).resolve() == target.resolve():
                target_commands.append(list(command))
            return real_run(command, *a, **kw)

        class ReachedSwitch(Exception):
            pass

        with mock.patch("subprocess.run", side_effect=recording_run), \
             mock.patch.object(rollout, "snapshot_file", side_effect=ReachedSwitch), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                rollout.main(args)
            except (ReachedSwitch, SystemExit) as outcome:
                return outcome, target_commands
        self.fail("main returned without reaching the switch or refusing")

    def test_registered_existing_target_is_reused(self) -> None:
        target, link, previous, status_root, args = self._existing_target_rollout()
        rollout.add_runtime_worktree(self.source, target, f"runtime-live-{self.target_sha[:12]}", self.target_sha)

        outcome, _commands = self._main_until_first_mutation(args, target)

        self.assertNotIsInstance(outcome, SystemExit, outcome)
        self.assertEqual(link.resolve(), previous.resolve())
        self.assertEqual((status_root / "scripts" / "ai-status.sh").read_text(), "old writer\n")

    def test_foreign_clone_with_same_head_and_branch_refuses_before_reading_or_switching(self) -> None:
        target, link, previous, status_root, args = self._existing_target_rollout()
        branch = f"runtime-live-{self.target_sha[:12]}"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(self.source), str(target)], capture_output=True, check=True)
        subprocess.run(["git", "checkout", "-q", "-b", branch, self.target_sha], cwd=target, capture_output=True, check=True)
        self.assertEqual(rollout.git(target, "rev-parse", "HEAD"), self.target_sha)
        self.assertEqual(rollout.git(target, "rev-parse", "--abbrev-ref", "HEAD"), branch)
        self.assertFalse(rollout.worktree_cleanliness.shares_git_common_dir(self.source, target))
        head_before = (target / ".git" / "HEAD").read_bytes()

        outcome, commands = self._main_until_first_mutation(args, target)

        self.assertIsInstance(outcome, SystemExit)
        self.assertIn("not a worktree of the source repository", str(outcome))
        self.assertFalse([command for command in commands if "status" in command], commands)
        self.assertTrue(all(command[:2] == ["git", "rev-parse"] for command in commands), commands)
        self.assertEqual(link.resolve(), previous.resolve())
        self.assertEqual((status_root / "scripts" / "ai-status.sh").read_text(), "old writer\n")
        self.assertEqual((target / ".git" / "HEAD").read_bytes(), head_before)


if __name__ == "__main__":
    unittest.main()
