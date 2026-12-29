#!/usr/bin/env python3
"""Pin the second stall tier: heartbeats are not evidence that work is happening.

`stall_after_seconds` compares `now` against `max(last_event_at,
last_process_activity_at)`, and `last_process_activity_at` advances whenever ANY
counter in the sampled process tree moves -- cpu_ticks, rchar, wchar,
read_bytes, write_bytes. That was chosen so a quiet-but-working CLI is not killed
mid-thought, and for a merely slow worker it is right.

It is wrong for a CLI that is blocked forever. On 2026-08-23 an antigravity
worker emitted a `python3 -c "..."` command whose body contained markdown
backtick fences; inside double quotes bash read them as command substitution,
forked a subshell, and blocked on a pipe that never closed. The CLI stayed up for
two hours and fifty-four minutes: twelve threads, ~0.4% CPU, three live TLS
sessions. cpu_ticks and rchar/wchar therefore kept moving every sample,
`last_process_activity_at` kept advancing, and the 300s stall timer never fired
even once. The workspace received zero writes across the whole window.

So storage I/O is the discriminator, and only over a long window. A rate
threshold does not work: a worker legitimately waiting on a model reply also
reports no CPU and no I/O, and would be killed by any instantaneous test. What
separates the two cases is duration -- minutes versus hours.

These tests state that contract so a future change cannot quietly fold
`last_disk_activity_at` back into the permissive signal.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import common
import supervisor
import worker_lifecycle
import worker_runner

TASK = {"id": "T-1", "status": "in_progress", "owner": "Claude", "reviewer": "Codex"}
STATUS = {"tasks": [TASK]}


def _ago(seconds: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _disk_subset(sample: dict[str, int]) -> dict[str, int]:
    """The projection the runner applies before deciding storage activity moved."""
    return {key: sample[key] for key in worker_runner.DISK_ACTIVITY_KEYS if key in sample}


class DiskActivitySubsetTests(unittest.TestCase):
    """The runner must not treat socket chatter as evidence of progress."""

    def test_disk_keys_exclude_cpu_and_character_io(self) -> None:
        # rchar/wchar count socket traffic too, so a blocked-but-connected CLI
        # keeps them moving. Only the block-layer counters go quiet.
        self.assertEqual(worker_runner.DISK_ACTIVITY_KEYS, ("read_bytes", "write_bytes"))
        for noisy in ("cpu_ticks", "rchar", "wchar", "processes"):
            self.assertNotIn(noisy, worker_runner.DISK_ACTIVITY_KEYS)

    def test_hung_process_sample_yields_an_unchanged_disk_subset(self) -> None:
        """The measured signature of the 2026-08-23 hang: counters move, disk does not."""
        before = {"processes": 2, "cpu_ticks": 4991, "rchar": 900, "wchar": 400,
                  "read_bytes": 8192, "write_bytes": 16384}
        after = {"processes": 2, "cpu_ticks": 4995, "rchar": 1400, "wchar": 700,
                 "read_bytes": 8192, "write_bytes": 16384}

        self.assertNotEqual(before, after, "the permissive signal would call this activity")
        self.assertEqual(_disk_subset(before), _disk_subset(after), "the disk signal must stay flat")

    def test_a_real_file_write_moves_the_disk_subset(self) -> None:
        before = {"cpu_ticks": 10, "read_bytes": 0, "write_bytes": 0}
        after = {"cpu_ticks": 10, "read_bytes": 0, "write_bytes": 4096}
        self.assertNotEqual(_disk_subset(before), _disk_subset(after))


class HardInactivityTerminationTests(unittest.TestCase):
    """poll_workers must reclaim a live worker that has written nothing for an hour."""

    def _worker(self, **overrides) -> dict:
        worker = {
            "run_id": "run-1",
            "status": "running",
            "task_id": "T-1",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "target_agent": "Antigravity",
            "queue_event_id": "evt-1",
            "pid": 999999,
            "retry_count": 0,
            "attempt_count": 1,
            "reason": "task_in_progress",
            # Both permissive signals look healthy, exactly as they did during
            # the real hang -- the runner kept heart-beating throughout.
            "last_event_at": _ago(5),
            "last_process_activity_at": _ago(5),
            "last_heartbeat_at": _ago(5),
        }
        worker.update(overrides)
        return worker

    def _poll(self, worker: dict, *, hard_inactivity_seconds=None, exits: bool = False) -> str:
        """The status after one poll, or after the next one if the process ``exits`` in between."""
        self.state = state = {
            "workers": {"run-1": copy.deepcopy(worker)},
            "queue": {"events": {"evt-1": {"status": "started"}}},
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
        }
        config = supervisor.load_config(".orchestrator/config.json")
        if hard_inactivity_seconds is not None:
            config.setdefault("supervisor", {})["hard_inactivity_seconds"] = hard_inactivity_seconds
        # `poll_workers` is wrapped in `_entrypoint`, which copies
        # `supervisor.__dict__` into this module's globals on every call. Patching
        # `worker_lifecycle` directly is therefore overwritten before the body
        # runs; `supervisor` is the namespace that survives the sync.
        patches = [
            # The check only applies to a live worker; a dead one is settled by
            # the existing missing-process path instead.
            mock.patch.object(supervisor, "pid_is_alive", side_effect=lambda pid: self.process_alive),
            mock.patch.object(supervisor, "terminate_worker_pid", return_value=True),
            mock.patch.object(supervisor, "load_status", return_value=STATUS),
            mock.patch.object(worker_lifecycle, "load_status", return_value=STATUS, create=True),
            mock.patch.object(supervisor, "worker_matches_current_assignment", return_value=True),
            mock.patch.object(supervisor, "higher_priority_ready_task_exists", return_value=False),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "console_log"),
        ]
        self.process_alive = True
        for patch in patches:
            patch.start()
        try:
            supervisor.poll_workers(config, state)
            if exits:
                self.process_alive = False
                supervisor.poll_workers(config, state)
        finally:
            for patch in patches:
                patch.stop()
        return str(state["workers"].get("run-1", {}).get("status"))

    def test_worker_silent_on_disk_for_an_hour_is_terminated(self) -> None:
        worker = self._worker(last_disk_activity_at=_ago(3700))
        # Told to stop, but it may still write: the run and its event stay open.
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=3600), "stalled")
        self.assertIn("no storage activity", self.state["workers"]["run-1"]["supervisor_stop_reason"])
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "started")
        # Settled once it is gone, for the reason it was stopped.
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=3600, exits=True), "failed")
        self.assertIn("no storage activity", self.state["workers"]["run-1"]["last_error"])
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "failed")

    def test_worker_writing_recently_survives(self) -> None:
        """A slow worker that still touches storage must not be reclaimed."""
        worker = self._worker(last_disk_activity_at=_ago(120))
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=3600), "running")

    def test_quiet_worker_under_the_window_survives(self) -> None:
        """Waiting on a model reply is quiet for minutes; that is not a hang."""
        worker = self._worker(last_disk_activity_at=_ago(900))
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=3600), "running")

    def test_zero_disables_the_tier(self) -> None:
        worker = self._worker(last_disk_activity_at=_ago(999999))
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=0), "running")

    def test_worker_without_the_field_is_untouched(self) -> None:
        """Workers started before this change carry no signal; do not guess one."""
        worker = self._worker()
        worker.pop("last_disk_activity_at", None)
        self.assertEqual(self._poll(worker, hard_inactivity_seconds=3600), "running")


CONFIG_ENV = (
    "ORCH_CONFIG_PATH",
    "PANTHEON_CONFIG_PATH",
    "ORCH_STATUS_ROOT",
    "PANTHEON_STATUS_ROOT",
)
# The worker and a process it starts in turn both report their nice value.
REPORT_NICE = (
    "import os, subprocess, sys; print(os.getpriority(os.PRIO_PROCESS, 0), flush=True); "
    "subprocess.run([sys.executable, '-c', 'import os; print(os.getpriority(os.PRIO_PROCESS, 0))'], check=True)"
)


def own_nice() -> int:
    return os.getpriority(os.PRIO_PROCESS, 0)


class RunnerCpuPriorityTests(unittest.TestCase):
    """The runner lowers CPU priority for the worker, never for the supervisor."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.status_path = self.root / "status.json"
        # These tests may themselves run inside a worker that is already niced.
        self.base = own_nice()

    def _config(self, worker_runtime: dict[str, object]) -> Path:
        example = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        example["worker_runtime"] = {**example["worker_runtime"], **worker_runtime}
        path = self.root / "config.json"
        path.write_text(json.dumps(example), encoding="utf-8")
        return path

    def _launch(self, config_path: Path) -> tuple[list[int], dict[str, object], str]:
        """Launch through the supervisor's own entry point and return what the worker saw."""
        env = {key: value for key, value in os.environ.items() if key not in CONFIG_ENV}
        env["ORCH_CONFIG_PATH"] = str(config_path)
        log_path = self.root / "worker.log"
        process, _ = common.spawn_background_process(
            [sys.executable, "-c", REPORT_NICE],
            cwd=self.root,
            log_path=log_path,
            env=env,
            run_id="nice-run",
            heartbeat_path=self.root / "heartbeat.json",
            status_path=self.status_path,
        )
        self.assertEqual(process.wait(timeout=60), 0, log_path.read_text(encoding="utf-8"))
        log = log_path.read_text(encoding="utf-8")
        reported = [int(line) for line in log.splitlines() if line.strip().isdigit()]
        return reported, json.loads(self.status_path.read_text(encoding="utf-8")), log

    def test_worker_tree_gets_configured_nice_and_launcher_keeps_its_own(self) -> None:
        wanted = min(19, self.base + 5)
        reported, status, _ = self._launch(self._config({"runner_nice": wanted}))
        self.assertEqual(reported, [wanted, wanted])
        self.assertEqual(own_nice(), self.base)
        self.assertEqual(
            status["cpu_priority"], {"requested_nice": wanted, "nice": wanted, "message": None}
        )

    def test_default_is_ten(self) -> None:
        self.assertEqual(worker_runner.DEFAULT_RUNNER_NICE, 10)
        reported, _, log = self._launch(self._config({}))
        self.assertEqual(reported, [max(10, self.base)] * 2)
        self.assertNotIn("worker_runner:", log)

    def test_zero_leaves_priority_alone(self) -> None:
        config_path = self._config({"runner_nice": 0})
        reported, status, log = self._launch(config_path)
        self.assertEqual(reported, [self.base] * 2)
        self.assertIsNone(status["cpu_priority"]["message"])
        self.assertNotIn("worker_runner:", log)
        with (
            mock.patch.dict(os.environ, {"ORCH_CONFIG_PATH": str(config_path)}),
            mock.patch.object(worker_runner.os, "setpriority") as setpriority,
        ):
            worker_runner.lower_cpu_priority()
        setpriority.assert_not_called()

    def test_unreadable_config_still_starts_worker_with_default(self) -> None:
        reported, status, log = self._launch(self.root / "missing.json")
        self.assertEqual(reported, [max(10, self.base)] * 2)
        self.assertIn("config unavailable", status["cpu_priority"]["message"])
        self.assertIn("cpu_priority in the runner status file", log)

    def test_refused_priority_still_starts_worker_and_records_why(self) -> None:
        config_path = self._config({"runner_nice": 19})
        output = self.root / "child.txt"
        child = f"import os; open({str(output)!r}, 'w').write(str(os.getpriority(os.PRIO_PROCESS, 0)))"
        with (
            mock.patch.dict(os.environ, {"ORCH_CONFIG_PATH": str(config_path)}),
            mock.patch.object(worker_runner.os, "getpriority", return_value=0),
            mock.patch.object(worker_runner.os, "setpriority", side_effect=PermissionError(13, "refused")),
            mock.patch.object(worker_runner.signal, "signal"),
        ):
            exit_code = worker_runner.main([
                "--run-id", "refused-run",
                "--heartbeat-path", str(self.root / "heartbeat.json"),
                "--status-path", str(self.status_path),
                "--", sys.executable, "-c", child,
            ])
        self.assertEqual(exit_code, 0)
        self.assertEqual(int(output.read_text(encoding="utf-8")), self.base)
        status = json.loads(self.status_path.read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "completed")
        self.assertIn("nice 19 not applied: PermissionError", status["cpu_priority"]["message"])

    def test_config_rejects_values_outside_the_nice_range(self) -> None:
        for value in (-1, 20, "10"):
            with self.subTest(value=value), self.assertRaises(common.ConfigError):
                common.load_config(self._config({"runner_nice": value}))


if __name__ == "__main__":
    unittest.main()
