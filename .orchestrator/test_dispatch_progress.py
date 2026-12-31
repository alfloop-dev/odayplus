import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import approval_queue
import common
import runtime_state
import supervisor as sv
import supervisor_watchdog
import watch_events
from adapters.base import DeliveryResult
from test_supervisor_watchdog import wait_until_awaited

sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts" / "orchestrator"))
import rollout_supervisor_runtime as rollout  # noqa: E402

PROVENANCE = {"code_sha": "1" * 40, "config_digest": "d" * 16}


def at(seconds):
    return (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=int(seconds))).strftime("%Y-%m-%dT%H:%M:%SZ")


class DispatchProgressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.path = self.tmp_dir / "state.json"
        self.pulses = []
        self.start = "2026-01-01T00:00:00Z"
        self.owner = dict(pid=os.getpid(), lifecycle="running", last_loop_started_at=self.start,
                          last_successful_loop_at="2025-12-31T23:59:00Z", last_heartbeat_at=self.start)

    def pulse(self, seconds, **override):
        disk = dict(supervisor=dict(self.owner, **override), workers={"live": 1}, queue={"pending": 2})
        self.path.write_text(json.dumps(disk))
        with patch.object(sv, "config_path", return_value=self.path), patch.object(
            sv, "utc_now", return_value=f"2026-01-01T00:{seconds // 60:02}:{seconds % 60:02}Z"
        ):
            sv.checkpoint_dispatch_progress({}, dict(supervisor=self.owner, workers={}, queue={}), self.pulses)
        return disk, json.loads(self.path.read_text())

    def test_only_heartbeat_changes(self):
        for elapsed in (61, 190, 310, 450, 600, 681):
            expected, actual = self.pulse(elapsed)
            expected["supervisor"]["last_heartbeat_at"] = f"2026-01-01T00:{elapsed // 60:02}:{elapsed % 60:02}Z"
            self.assertEqual(expected, actual)
            self.assertEqual(self.owner, actual["supervisor"])

    def test_skip_recent(self):
        before, after = self.pulse(59)
        self.assertEqual(before, after)

    def test_do_not_revive_or_overwrite(self):
        for change in (dict(pid=-1), dict(lifecycle="stopping"), dict(last_loop_started_at="other"),
                       dict(last_heartbeat_at="2026-01-01T00:04:00Z")):
            before, after = self.pulse(90, **change)
            self.assertEqual(before, after)
            self.assertEqual(self.start, self.owner["last_heartbeat_at"])

    def test_long_round_distinguishes_progress_from_stall(self):
        for elapsed in (110, 220, 330, 440, 550, 681):
            self.pulse(elapsed)
        self.assertEqual(sv.peak_heartbeat_gap([self.start, *self.pulses]), 131)
        self.assertEqual(sv.peak_heartbeat_gap([self.start, self.pulses[-1]]), 681)

    def test_concurrent_queue_and_worker_updates_preserved_on_checkpoint(self):
        concurrent_workers = {
            "run-new": {"status": "running", "task_id": "TASK-999", "last_heartbeat_at": "2026-01-01T00:01:10Z"}
        }
        concurrent_queue = {
            "events": {
                "evt-1": {"status": "pending", "task_id": "TASK-999"},
                "evt-2": {"status": "queued", "task_id": "TASK-1000"},
            }
        }
        disk = dict(
            supervisor=dict(self.owner),
            workers=concurrent_workers,
            queue=concurrent_queue,
        )
        self.path.write_text(json.dumps(disk))
        in_memory = dict(
            supervisor=self.owner,
            workers={"run-stale": {"status": "started"}},
            queue={"events": {}},
        )
        with patch.object(sv, "config_path", return_value=self.path), patch.object(
            sv, "utc_now", return_value="2026-01-01T00:01:30Z"
        ):
            sv.checkpoint_dispatch_progress({}, in_memory, self.pulses)

        actual = json.loads(self.path.read_text())
        self.assertEqual(actual["supervisor"]["last_heartbeat_at"], "2026-01-01T00:01:30Z")
        self.assertEqual(self.owner["last_heartbeat_at"], "2026-01-01T00:01:30Z")
        self.assertEqual(actual["supervisor"]["last_successful_loop_at"], "2025-12-31T23:59:00Z")
        self.assertEqual(actual["workers"], concurrent_workers)
        self.assertEqual(actual["queue"], concurrent_queue)
        self.assertEqual(self.pulses, ["2026-01-01T00:01:30Z"])

    def test_log_runtime_summary_uses_peak_heartbeat_gap(self):
        state = {
            "supervisor": {
                "last_heartbeat_at": "2026-01-01T00:11:21Z",
                "lifecycle": "running",
                "mode_status": "active",
            }
        }
        with patch.object(sv, "console_log") as mock_log:
            sv.log_runtime_summary(
                state,
                {},
                changed=False,
                quiet=False,
                verbose=False,
                previous_heartbeat="2026-01-01T00:00:00Z",
                loop_pulses=(
                    "2026-01-01T00:01:50Z",
                    "2026-01-01T00:03:40Z",
                    "2026-01-01T00:05:30Z",
                    "2026-01-01T00:07:20Z",
                    "2026-01-01T00:09:10Z",
                ),
                warn_after_seconds=240.0,
            )
        lines = [call.args[0] for call in mock_log.call_args_list]
        self.assertTrue(any("lag=131.0s" in line for line in lines), lines)
        self.assertFalse(any("WARNING heartbeat lag exceeded threshold" in line for line in lines), lines)

        with patch.object(sv, "console_log") as mock_log:
            sv.log_runtime_summary(
                state,
                {},
                changed=False,
                quiet=False,
                verbose=False,
                previous_heartbeat="2026-01-01T00:00:00Z",
                loop_pulses=(
                    "2026-01-01T00:01:50Z",
                    "2026-01-01T00:08:10Z",
                ),
                warn_after_seconds=240.0,
            )
        lines = [call.args[0] for call in mock_log.call_args_list]
        warnings = [line for line in lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, lines)
        self.assertIn("380.0s > 240.0s", warnings[0])

    def _run_once_replay(self, *, stage_durations, pre_poll_check=None):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [120.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        prior_successful = "2025-12-31T23:57:00Z"
        initial_state = {
            "supervisor": {
                "pid": os.getpid(),
                "started_at": "2025-12-31T23:55:00Z",
                "lifecycle": "running",
                "last_heartbeat_at": "2026-01-01T00:00:00Z",
                "last_successful_loop_at": prior_successful,
            },
            "workers": {},
            "queue": {"events": {}},
        }
        self.path.write_text(json.dumps(initial_state))
        event_queue_path = self.tmp_dir / "event-queue.jsonl"
        event_queue_path.write_text("")
        config = {
            "paths": {
                "state_file": str(self.path),
                "event_queue": str(event_queue_path),
                "approval_queue": str(self.tmp_dir / "approvals.json"),
                "status_file": str(self.tmp_dir / "ai-status.json"),
            },
            "supervisor": {
                "poll_interval_seconds": 180.0,
                "heartbeat_warn_after_seconds": 240.0,
            },
        }

        observations = []
        logged_lines = []

        def record_disk(label):
            disk_sup = json.loads(self.path.read_text()).get("supervisor", {})
            observations.append((label, fake_utc_now(), disk_sup.get("last_heartbeat_at"), disk_sup.get("last_successful_loop_at")))

        def advance(label, seconds):
            def _stage(*_args, **_kwargs):
                record_disk(f"before:{label}")
                clock[0] += seconds
                if label == "poll_workers" and pre_poll_check is not None:
                    pre_poll_check(fake_utc_now(), json.loads(self.path.read_text()).get("supervisor", {}))
                return False

            return _stage

        with ExitStack() as stack:
            stack.enter_context(patch.object(sv, "_BOOT_RECONCILED", True))
            stack.enter_context(patch.object(sv, "utc_now", side_effect=fake_utc_now))
            stack.enter_context(patch.object(sv.time, "monotonic", side_effect=fake_monotonic))
            stack.enter_context(patch.object(sv, "write_supervisor_pid"))
            stack.enter_context(patch.object(sv, "load_discussion_planning_state", return_value={}))
            stack.enter_context(patch.object(sv, "loaded_runtime_provenance", return_value={}))
            stack.enter_context(patch.object(sv, "compute_mode_occupancy", return_value={}))
            stack.enter_context(patch.object(sv, "continue_or_skip_empty"))
            stack.enter_context(patch.object(sv, "expire_provider_dispatch_pauses", return_value=False))
            stack.enter_context(patch.object(sv, "prune_stale_approvals", return_value=False))
            stack.enter_context(patch.object(sv, "load_provider_report", return_value={}))
            stack.enter_context(patch.object(sv, "auto_materialize_discussion_planning", return_value=False))
            stack.enter_context(patch.object(sv, "check_control_plane", return_value=False))
            stack.enter_context(patch.object(sv, "consume_human_continuation_approvals", return_value=False))
            stack.enter_context(
                patch.object(sv.release_lease_integration, "process_release_lease_issuance", return_value=False)
            )
            stack.enter_context(patch.object(sv, "reconcile_queue_records", return_value=False))
            stack.enter_context(patch.object(sv, "prune_event_queue", return_value=False))
            stack.enter_context(patch.object(sv, "check_branch_drift", return_value=False))
            stack.enter_context(patch.object(sv, "trim_worker_history"))
            stack.enter_context(patch.object(sv, "trim_seen_events"))
            stack.enter_context(patch.object(sv, "prune_orphan_worktrees", return_value=False))
            stack.enter_context(patch.object(sv, "maintain_worker_scratch", return_value=False))
            stack.enter_context(patch.object(sv, "maybe_auto_commit_archive", return_value=False))
            stack.enter_context(patch.object(sv, "refresh_dashboard_runtime_artifacts"))
            stack.enter_context(patch.object(sv, "safe_load_approval_state", return_value={}))
            stack.enter_context(
                patch.object(sv, "console_log", side_effect=lambda msg, **_kw: logged_lines.append(msg))
            )
            for name, seconds in stage_durations.items():
                stack.enter_context(patch.object(sv, name, side_effect=advance(name, seconds)))
            sv.run_once(config, watch=False, once=True)

        final_state = json.loads(self.path.read_text())
        return final_state, observations, logged_lines, prior_successful

    def test_run_once_681s_advancing_replay_avoids_expiry_and_preserves_metrics(self):
        final_state, observations, logged_lines, prior_successful = self._run_once_replay(
            stage_durations={
                "sync_coordination_files": 120.0,
                "poll_workers": 171.0,
                "reconcile_capacity_controller": 110.0,
                "dispatch_ready_tasks": 128.0,
                "process_queue": 110.0,
                "sync_github_bus": 42.0,
            }
        )
        sup = final_state["supervisor"]
        published = ["2026-01-01T00:00:00Z"]
        for _label, _now, disk_hb, disk_last_ok in observations:
            self.assertEqual(disk_last_ok, prior_successful)
            if disk_hb and disk_hb != published[-1]:
                published.append(disk_hb)
        if sup["last_heartbeat_at"] != published[-1]:
            published.append(sup["last_heartbeat_at"])

        self.assertGreaterEqual(len(published), 6, observations)
        self.assertLessEqual(sv.peak_heartbeat_gap(published), 171.0)
        for label, now_iso, disk_hb, _disk_last_ok in observations:
            now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
            disk_state = {"supervisor": {"last_heartbeat_at": disk_hb, "lifecycle": "running"}}
            health = supervisor_watchdog.evaluate_supervisor_health(
                disk_state, os.getpid(), True, now_dt, {"heartbeat_stale_seconds": 360.0}
            )
            self.assertTrue(health["healthy"], (label, now_iso, disk_hb, health))
        self.assertEqual(sup["last_loop_duration_ms"], 681000)
        self.assertEqual(sup["last_successful_loop_at"], sup["last_loop_finished_at"])
        self.assertEqual(sup["last_stage_timings_ms"]["scan_coordination_and_poll"], 291000)
        self.assertEqual(sup["last_stage_timings_ms"]["dispatch_and_queue"], 348000)
        self.assertEqual(sup["last_stage_timings_ms"]["github_bus"], 42000)
        self.assertEqual(sup["slowest_stage"], "dispatch_and_queue")
        self.assertEqual(sup["slowest_stage_duration_ms"], 348000)
        self.assertFalse(
            any("WARNING heartbeat lag exceeded threshold" in line for line in logged_lines),
            logged_lines,
        )

    def test_run_once_681s_stalled_substage_still_expires_and_warns(self):
        stall_snapshot = {}

        def capture_stall(now_iso, disk_sup):
            stall_snapshot["now"] = now_iso
            stall_snapshot["disk_hb"] = disk_sup.get("last_heartbeat_at")
            stall_snapshot["stale_seconds"] = sv.heartbeat_lag_seconds(
                disk_sup.get("last_heartbeat_at"), now_iso
            )
            stall_snapshot["health"] = supervisor_watchdog.evaluate_supervisor_health(
                {"supervisor": disk_sup},
                os.getpid(),
                True,
                datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                {"heartbeat_stale_seconds": 360.0},
            )

        final_state, _observations, logged_lines, _prior_successful = self._run_once_replay(
            stage_durations={
                "sync_coordination_files": 20.0,
                "poll_workers": 400.0,
                "reconcile_capacity_controller": 0.0,
                "dispatch_ready_tasks": 150.0,
                "process_queue": 70.0,
                "sync_github_bus": 41.0,
            },
            pre_poll_check=capture_stall,
        )
        sup = final_state["supervisor"]
        self.assertEqual(stall_snapshot["disk_hb"], "2026-01-01T00:02:00Z")
        self.assertEqual(stall_snapshot["stale_seconds"], 420.0)
        self.assertGreater(stall_snapshot["stale_seconds"], 360.0)
        self.assertFalse(stall_snapshot["health"]["healthy"])
        self.assertEqual(stall_snapshot["health"]["reason"], "stale_heartbeat")
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("420.0s > 240.0s", warnings[0])
        self.assertEqual(sup["last_loop_duration_ms"], 681000)
        self.assertEqual(sup["slowest_stage"], "scan_coordination_and_poll")
        self.assertEqual(sup["slowest_stage_duration_ms"], 420000)


class DispatchProgressRaceAndMergeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.state_path = self.tmp_dir / "state.json"
        self.queue_path = self.tmp_dir / "event-queue.jsonl"
        self.status_path = self.tmp_dir / "ai-status.json"
        self.approval_path = self.tmp_dir / "approvals.json"
        self.queue_path.write_text("", encoding="utf-8")
        self.status_path.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        self.approval_path.write_text(json.dumps({"pending": []}), encoding="utf-8")
        self.config = {
            "paths": {
                "state_file": str(self.state_path),
                "event_queue": str(self.queue_path),
                "approval_queue": str(self.approval_path),
                "status_file": str(self.status_path),
                "activity_log": str(self.tmp_dir / "activity.jsonl"),
                "evidence_dir": str(self.tmp_dir / "evidence"),
            },
            "supervisor": {
                "poll_interval_seconds": 180.0,
                "heartbeat_warn_after_seconds": 240.0,
            },
            "watcher": {
                "enqueue_runtime_events": True,
            },
        }
        self.pid = os.getpid()
        self.loop_start = "2026-01-01T00:00:00Z"
        self.prior_ok = "2025-12-31T23:55:00Z"
        self.h0 = "2026-01-01T00:00:00Z"
        self.h1 = "2026-01-01T00:02:00Z"
        self.h2 = "2026-01-01T00:04:00Z"

    def _seed_running_state(self, *, heartbeat=None, workers=None, queue_events=None, dispatch_pauses=None):
        state = runtime_state.default_state()
        state["supervisor"].update(
            {
                "pid": self.pid,
                "started_at": "2025-12-31T23:50:00Z",
                "lifecycle": "running",
                "last_loop_started_at": self.loop_start,
                "last_heartbeat_at": heartbeat or self.h0,
                "last_successful_loop_at": self.prior_ok,
            }
        )
        if workers:
            state["workers"] = workers
        if queue_events:
            state["queue"]["events"] = queue_events
        if dispatch_pauses:
            state["provider_guardrails"]["dispatch_pauses"] = dispatch_pauses
        runtime_state.save_runtime_state(self.config, state)
        return state

    def test_stale_clear_provider_pause_does_not_roll_back_heartbeat_h1(self):
        self.queue_path.write_text(
            json.dumps({"event_id": "evt-live", "task_id": "TASK-1"}) + "\n", encoding="utf-8"
        )
        self._seed_running_state(
            heartbeat=self.h0,
            dispatch_pauses={
                "codex": {
                    "provider": "codex",
                    "paused_at": "2025-12-31T23:59:00Z",
                    "summary": "rate limit",
                    "reason": "rate limit",
                }
            },
        )
        # Auxiliary writer (--clear-provider-pause) reads H0 before H1 is published.
        stale_cli_state = runtime_state.load_runtime_state(self.config)
        # Main supervisor reads H0 and publishes H1.
        owner_state = runtime_state.load_runtime_state(self.config)
        pulses = []
        with patch.object(sv, "utc_now", return_value=self.h1):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        self.assertEqual(pulses, [self.h1])
        self.assertEqual(json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"], self.h1)

        # Auxiliary writer clears the pause and also brings a concurrent worker + queue update.
        stale_cli_state["workers"]["run-cli"] = {
            "run_id": "run-cli",
            "status": "running",
            "queue_event_id": "evt-live",
        }
        stale_cli_state["queue"]["events"]["evt-live"] = {
            "event_id": "evt-live",
            "status": "started",
            "run_id": "run-cli",
        }
        with patch.object(sv, "write_activity_log"), patch.object(sv, "utc_now", return_value=self.h1):
            cleared = sv.clear_provider_dispatch_pause(self.config, stale_cli_state, "codex")
        self.assertTrue(cleared)
        runtime_state.save_runtime_state(self.config, stale_cli_state)

        after_stale_save = json.loads(self.state_path.read_text())
        self.assertEqual(after_stale_save["supervisor"]["last_heartbeat_at"], self.h1)
        self.assertEqual(after_stale_save["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertNotIn("codex", after_stale_save["provider_guardrails"]["dispatch_pauses"])
        self.assertIn("run-cli", after_stale_save["workers"])
        self.assertEqual(after_stale_save["queue"]["events"]["evt-live"]["status"], "started")

        # Next checkpoint must publish H2 cleanly.
        with patch.object(sv, "utc_now", return_value=self.h2):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        after_h2 = json.loads(self.state_path.read_text())
        self.assertEqual(after_h2["supervisor"]["last_heartbeat_at"], self.h2)
        self.assertEqual(after_h2["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertEqual(pulses, [self.h1, self.h2])
        self.assertIn("run-cli", after_h2["workers"])
        self.assertEqual(after_h2["queue"]["events"]["evt-live"]["status"], "started")

    def test_stale_watch_events_scan_does_not_roll_back_heartbeat_h1(self):
        self.queue_path.write_text(
            json.dumps({"event_id": "evt-watch", "task_id": "TASK-2"}) + "\n", encoding="utf-8"
        )
        self._seed_running_state(heartbeat=self.h0)
        stale_watcher_state = runtime_state.load_runtime_state(self.config)
        owner_state = runtime_state.load_runtime_state(self.config)
        pulses = []
        with patch.object(sv, "utc_now", return_value=self.h1):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        self.assertEqual(pulses, [self.h1])

        stale_watcher_state["workers"]["run-watch"] = {
            "run_id": "run-watch",
            "status": "running",
            "queue_event_id": "evt-watch",
        }
        stale_watcher_state["queue"]["events"]["evt-watch"] = {
            "event_id": "evt-watch",
            "status": "started",
            "run_id": "run-watch",
        }
        snapshot = {
            "tasks": {"TASK-2": {"status": "ready"}},
            "recent_terminal_tasks": [],
            "pending_handoff_keys": [],
        }
        with (
            patch.object(watch_events, "enqueue_runtime_events_enabled", return_value=True),
            patch.object(watch_events, "load_status", return_value={"tasks": []}),
            patch.object(watch_events, "build_snapshot", return_value=snapshot),
            patch.object(watch_events, "compute_events", return_value=[]),
            patch.object(watch_events, "utc_now", return_value=self.h1),
        ):
            watch_events.run_scan(self.config, stale_watcher_state, replay=False)

        after_scan = json.loads(self.state_path.read_text())
        self.assertEqual(after_scan["supervisor"]["last_heartbeat_at"], self.h1)
        self.assertEqual(after_scan["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertIn("run-watch", after_scan["workers"])
        self.assertEqual(after_scan["queue"]["events"]["evt-watch"]["status"], "started")

        with patch.object(sv, "utc_now", return_value=self.h2):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        after_h2 = json.loads(self.state_path.read_text())
        self.assertEqual(after_h2["supervisor"]["last_heartbeat_at"], self.h2)
        self.assertEqual(after_h2["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertEqual(pulses, [self.h1, self.h2])

    def test_checkpoint_lock_wait_uses_in_lock_publish_timestamp(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [200.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        owner_state = self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        pulses = ["2026-01-01T00:00:00Z"]
        observed_before_write = {}
        real_lock = sv.runtime_state_transaction_lock

        @contextmanager
        def delayed_lock(lock_path):
            # Substage finished at t=200, but lock is not acquired until t=401.
            clock[0] = 401.0
            with real_lock(lock_path):
                disk = json.loads(self.state_path.read_text())
                disk_hb = disk["supervisor"]["last_heartbeat_at"]
                now_iso = fake_utc_now()
                observed_before_write["disk_hb"] = disk_hb
                observed_before_write["now"] = now_iso
                observed_before_write["age"] = sv.heartbeat_lag_seconds(disk_hb, now_iso)
                observed_before_write["health"] = supervisor_watchdog.evaluate_supervisor_health(
                    disk,
                    self.pid,
                    True,
                    datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                    {"heartbeat_stale_seconds": 360.0},
                )
                yield

        with (
            patch.object(sv, "utc_now", side_effect=fake_utc_now),
            patch.object(sv, "runtime_state_transaction_lock", side_effect=delayed_lock),
        ):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)

        self.assertEqual(observed_before_write["disk_hb"], "2026-01-01T00:00:00Z")
        self.assertEqual(observed_before_write["age"], 401.0)
        self.assertFalse(observed_before_write["health"]["healthy"])
        self.assertEqual(observed_before_write["health"]["reason"], "stale_heartbeat")
        expected_ts = "2026-01-01T00:06:41Z"
        after = json.loads(self.state_path.read_text())
        self.assertEqual(after["supervisor"]["last_heartbeat_at"], expected_ts)
        self.assertEqual(owner_state["supervisor"]["last_heartbeat_at"], expected_ts)
        self.assertEqual(pulses, ["2026-01-01T00:00:00Z", expected_ts])
        self.assertEqual(sv.peak_heartbeat_gap(pulses), 401.0)

    def test_run_once_lock_wait_t0_t200_t401_warns_and_preserves_duration(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_lock = sv.runtime_state_transaction_lock
        delayed_once = [False]
        observed_stale = {}
        logged_lines = []

        @contextmanager
        def delayed_lock(lock_path):
            if not delayed_once[0] and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
                with real_lock(lock_path):
                    disk = json.loads(self.state_path.read_text())
                    now_iso = fake_utc_now()
                    observed_stale["age"] = sv.heartbeat_lag_seconds(
                        disk["supervisor"]["last_heartbeat_at"], now_iso
                    )
                    observed_stale["health"] = supervisor_watchdog.evaluate_supervisor_health(
                        disk,
                        self.pid,
                        True,
                        datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                        {"heartbeat_stale_seconds": 360.0},
                    )
                    yield
                return
            with real_lock(lock_path):
                yield

        def advance_sync(*_args, **_kwargs):
            clock[0] = 200.0
            return False

        with ExitStack() as stack:
            stack.enter_context(patch.object(sv, "_BOOT_RECONCILED", True))
            stack.enter_context(patch.object(sv, "utc_now", side_effect=fake_utc_now))
            stack.enter_context(patch.object(sv.time, "monotonic", side_effect=fake_monotonic))
            stack.enter_context(patch.object(sv, "runtime_state_transaction_lock", side_effect=delayed_lock))
            stack.enter_context(patch.object(sv, "write_supervisor_pid"))
            stack.enter_context(patch.object(sv, "load_discussion_planning_state", return_value={}))
            stack.enter_context(patch.object(sv, "loaded_runtime_provenance", return_value={}))
            stack.enter_context(patch.object(sv, "compute_mode_occupancy", return_value={}))
            stack.enter_context(patch.object(sv, "continue_or_skip_empty"))
            stack.enter_context(patch.object(sv, "expire_provider_dispatch_pauses", return_value=False))
            stack.enter_context(patch.object(sv, "prune_stale_approvals", return_value=False))
            stack.enter_context(patch.object(sv, "load_provider_report", return_value={}))
            stack.enter_context(patch.object(sv, "auto_materialize_discussion_planning", return_value=False))
            stack.enter_context(patch.object(sv, "check_control_plane", return_value=False))
            stack.enter_context(patch.object(sv, "consume_human_continuation_approvals", return_value=False))
            stack.enter_context(
                patch.object(sv.release_lease_integration, "process_release_lease_issuance", return_value=False)
            )
            stack.enter_context(patch.object(sv, "reconcile_queue_records", return_value=False))
            stack.enter_context(patch.object(sv, "prune_event_queue", return_value=False))
            stack.enter_context(patch.object(sv, "check_branch_drift", return_value=False))
            stack.enter_context(patch.object(sv, "trim_worker_history"))
            stack.enter_context(patch.object(sv, "trim_seen_events"))
            stack.enter_context(patch.object(sv, "prune_orphan_worktrees", return_value=False))
            stack.enter_context(patch.object(sv, "maintain_worker_scratch", return_value=False))
            stack.enter_context(patch.object(sv, "maybe_auto_commit_archive", return_value=False))
            stack.enter_context(patch.object(sv, "refresh_dashboard_runtime_artifacts"))
            stack.enter_context(patch.object(sv, "safe_load_approval_state", return_value={}))
            stack.enter_context(
                patch.object(sv, "console_log", side_effect=lambda msg, **_kw: logged_lines.append(msg))
            )
            stack.enter_context(patch.object(sv, "sync_coordination_files", side_effect=advance_sync))
            for noop in (
                "poll_workers",
                "reconcile_capacity_controller",
                "dispatch_ready_tasks",
                "process_queue",
                "sync_github_bus",
            ):
                stack.enter_context(patch.object(sv, noop, return_value=False))
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(observed_stale["age"], 401.0)
        self.assertFalse(observed_stale["health"]["healthy"])
        self.assertEqual(observed_stale["health"]["reason"], "stale_heartbeat")
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_state = json.loads(self.state_path.read_text())
        self.assertEqual(final_state["supervisor"]["last_loop_duration_ms"], 401000)
        self.assertEqual(final_state["supervisor"]["last_heartbeat_at"], "2026-01-01T00:06:41Z")

    def test_merge_supervisor_same_pid_same_loop_running_monotonic_unmarked(self):
        disk = runtime_state.default_state()
        disk["supervisor"].update(
            {
                "pid": 100,
                "lifecycle": "running",
                "last_loop_started_at": self.loop_start,
                "last_heartbeat_at": self.h1,
                "last_successful_loop_at": self.prior_ok,
            }
        )
        mem = runtime_state.default_state()
        mem["supervisor"].update(
            {
                "pid": 100,
                "lifecycle": "running",
                "last_loop_started_at": self.loop_start,
                "last_heartbeat_at": self.h0,
                "last_successful_loop_at": self.prior_ok,
                "mode_status": "active",
            }
        )
        merged = runtime_state.merge_runtime_states(disk, mem)
        self.assertEqual(merged["supervisor"]["last_heartbeat_at"], self.h1)
        self.assertEqual(merged["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertEqual(merged["supervisor"]["mode_status"], "active")

    def test_merge_supervisor_does_not_revive_stopping(self):
        self._seed_running_state(heartbeat=self.h0)
        stale_aux = runtime_state.load_runtime_state(self.config)
        stale_modified = runtime_state.default_state()
        stale_modified["supervisor"].update(
            {
                "pid": self.pid,
                "started_at": "2025-12-31T23:50:00Z",
                "lifecycle": "running",
                "last_loop_started_at": self.loop_start,
                "last_heartbeat_at": self.h2,
                "last_successful_loop_at": self.prior_ok,
            }
        )
        stopper = runtime_state.load_runtime_state(self.config)
        stopper["supervisor"]["lifecycle"] = "stopping"
        stopper["supervisor"]["last_heartbeat_at"] = self.h1
        runtime_state.save_runtime_state(self.config, stopper)

        # Unchanged auxiliary writer cannot revive stopping.
        runtime_state.save_runtime_state(self.config, stale_aux)
        saved = json.loads(self.state_path.read_text())
        self.assertEqual(saved["supervisor"]["lifecycle"], "stopping")
        self.assertEqual(saved["supervisor"]["last_heartbeat_at"], self.h1)

        # Unmarked stale running snapshot cannot revive stopping.
        runtime_state.save_runtime_state(self.config, stale_modified)
        saved = json.loads(self.state_path.read_text())
        self.assertEqual(saved["supervisor"]["lifecycle"], "stopping")
        self.assertEqual(saved["supervisor"]["last_heartbeat_at"], self.h1)

    def test_merge_supervisor_different_pid_stale_vs_takeover(self):
        disk = runtime_state.default_state()
        disk["supervisor"].update(
            {
                "pid": 200,
                "started_at": "2026-01-01T00:05:00Z",
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:05:00Z",
                "last_heartbeat_at": "2026-01-01T00:06:00Z",
                "last_successful_loop_at": "2026-01-01T00:05:30Z",
            }
        )
        # Old owner without READ_BASE_KEY cannot overwrite new owner.
        stale_unmarked = runtime_state.default_state()
        stale_unmarked["supervisor"].update(
            {
                "pid": 100,
                "started_at": "2026-01-01T00:00:00Z",
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:01:00Z",
                "last_heartbeat_at": "2026-01-01T00:09:00Z",
                "last_successful_loop_at": "2026-01-01T00:00:30Z",
            }
        )
        merged = runtime_state.merge_runtime_states(disk, stale_unmarked)
        self.assertEqual(merged["supervisor"]["pid"], 200)
        self.assertEqual(merged["supervisor"]["started_at"], "2026-01-01T00:05:00Z")
        self.assertEqual(merged["supervisor"]["last_heartbeat_at"], "2026-01-01T00:06:00Z")
        self.assertEqual(merged["supervisor"]["last_successful_loop_at"], "2026-01-01T00:05:30Z")

        # Old owner with READ_BASE_KEY that also modified supervisor fields cannot overwrite new owner.
        stale_marked = runtime_state.default_state()
        stale_marked["supervisor"].update(stale_unmarked["supervisor"])
        stale_marked[runtime_state.READ_BASE_KEY] = {
            "supervisor": {**stale_unmarked["supervisor"], "last_heartbeat_at": "2026-01-01T00:01:00Z"},
            "handoff_blocks": {},
            "open_workers": [],
        }
        merged_marked = runtime_state.merge_runtime_states(disk, stale_marked)
        self.assertEqual(merged_marked["supervisor"]["pid"], 200)
        self.assertEqual(merged_marked["supervisor"]["last_successful_loop_at"], "2026-01-01T00:05:30Z")

        # Legitimate takeover (read disk PID 200, changed to PID 300) must succeed.
        takeover = runtime_state.default_state()
        takeover[runtime_state.READ_BASE_KEY] = {
            "supervisor": dict(disk["supervisor"]),
            "handoff_blocks": {},
            "open_workers": [],
        }
        takeover["supervisor"].update(
            {
                "pid": 300,
                "started_at": "2026-01-01T00:10:00Z",
                "lifecycle": "starting",
                "last_loop_started_at": None,
                "last_heartbeat_at": "2026-01-01T00:10:00Z",
                "last_successful_loop_at": None,
            }
        )
        # Only who has just taken the singleton lock may do so.
        self.assertEqual(runtime_state.merge_runtime_states(disk, deepcopy(takeover))["supervisor"]["pid"], 200)
        merged_takeover = runtime_state.merge_runtime_states(disk, takeover, takes_over=True)
        self.assertEqual(merged_takeover["supervisor"]["pid"], 300)
        self.assertEqual(merged_takeover["supervisor"]["lifecycle"], "starting")

    def test_merge_supervisor_different_loop_stale_vs_advance(self):
        disk = runtime_state.default_state()
        disk["supervisor"].update(
            {
                "pid": 100,
                "started_at": "2025-12-31T23:50:00Z",
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:10:00Z",
                "last_loop_seq": 2,
                "last_heartbeat_at": "2026-01-01T00:11:00Z",
                "last_successful_loop_at": "2026-01-01T00:09:50Z",
            }
        )
        stale_old_loop = runtime_state.default_state()
        stale_old_loop["supervisor"].update(
            {
                "pid": 100,
                "started_at": "2025-12-31T23:50:00Z",
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:00:00Z",
                "last_loop_seq": 1,
                "last_heartbeat_at": "2026-01-01T00:12:00Z",
                "last_successful_loop_at": "2025-12-31T23:55:00Z",
            }
        )
        merged = runtime_state.merge_runtime_states(disk, stale_old_loop)
        self.assertEqual(merged["supervisor"]["last_loop_started_at"], "2026-01-01T00:10:00Z")
        self.assertEqual(merged["supervisor"]["last_heartbeat_at"], "2026-01-01T00:11:00Z")
        self.assertEqual(merged["supervisor"]["last_successful_loop_at"], "2026-01-01T00:09:50Z")

        # Legitimate advance from L2 to L3 succeeds.
        advance = runtime_state.default_state()
        advance[runtime_state.READ_BASE_KEY] = {
            "supervisor": dict(disk["supervisor"]),
            "handoff_blocks": {},
            "open_workers": [],
        }
        advance["supervisor"].update(
            {
                "pid": 100,
                "started_at": "2025-12-31T23:50:00Z",
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:15:00Z",
                "last_loop_seq": 3,
                "last_heartbeat_at": "2026-01-01T00:15:00Z",
                "last_successful_loop_at": "2026-01-01T00:14:50Z",
            }
        )
        merged_adv = runtime_state.merge_runtime_states(disk, advance)
        self.assertEqual(merged_adv["supervisor"]["last_loop_started_at"], "2026-01-01T00:15:00Z")
        self.assertEqual(merged_adv["supervisor"]["last_successful_loop_at"], "2026-01-01T00:14:50Z")

    def test_merge_supervisor_completed_same_loop_preserves_success_timestamp(self):
        disk = runtime_state.default_state()
        disk["supervisor"].update(
            {
                "pid": 100,
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:00:00Z",
                "last_loop_finished_at": "2026-01-01T00:05:00Z",
                "last_loop_seq": 2,
                "last_finished_loop_seq": 2,
                "last_heartbeat_at": "2026-01-01T00:05:00Z",
                "last_successful_loop_at": "2026-01-01T00:05:00Z",
                "last_loop_duration_ms": 300000,
            }
        )
        stale_mid_loop = runtime_state.default_state()
        stale_mid_loop["supervisor"].update(
            {
                "pid": 100,
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:00:00Z",
                "last_loop_finished_at": None,
                "last_loop_seq": 2,
                "last_finished_loop_seq": 1,
                "last_heartbeat_at": "2026-01-01T00:03:00Z",
                "last_successful_loop_at": "2025-12-31T23:55:00Z",
            }
        )
        merged = runtime_state.merge_runtime_states(disk, stale_mid_loop)
        self.assertEqual(merged["supervisor"]["last_successful_loop_at"], "2026-01-01T00:05:00Z")
        self.assertEqual(merged["supervisor"]["last_loop_finished_at"], "2026-01-01T00:05:00Z")
        self.assertEqual(merged["supervisor"]["last_heartbeat_at"], "2026-01-01T00:05:00Z")

    def test_checkpoint_in_lock_races_abort_without_mutating_owner_or_disk(self):
        cases = (
            ("stopping", {"lifecycle": "stopping"}),
            ("new_pid", {"pid": self.pid + 1000}),
            ("new_loop", {"last_loop_started_at": "2026-01-01T00:01:30Z"}),
            ("newer_heartbeat", {"last_heartbeat_at": "2026-01-01T00:03:00Z"}),
        )
        for label, change in cases:
            with self.subTest(label=label):
                self.state_path.unlink(missing_ok=True)
                owner_state = self._seed_running_state(heartbeat=self.h0)
                pulses = []
                real_lock = sv.runtime_state_transaction_lock
                raced_state = {}

                @contextmanager
                def racing_lock(
                    lock_path,
                    _real_lock=real_lock,
                    _change=change,
                    _raced_state=raced_state,
                ):
                    with _real_lock(lock_path):
                        disk = json.loads(self.state_path.read_text())
                        disk["supervisor"].update(_change)
                        self.state_path.write_text(json.dumps(disk))
                        _raced_state["snapshot"] = disk
                        yield

                with (
                    patch.object(sv, "utc_now", return_value=self.h1),
                    patch.object(sv, "runtime_state_transaction_lock", side_effect=racing_lock),
                ):
                    sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)

                self.assertEqual(json.loads(self.state_path.read_text()), raced_state["snapshot"])
                self.assertEqual(owner_state["supervisor"]["last_heartbeat_at"], self.h0)
                self.assertEqual(pulses, [])

    def test_checkpoint_in_lock_race_with_stale_save_preserves_h1_then_publishes_h2(self):
        self.queue_path.write_text(
            json.dumps({"event_id": "evt-race", "task_id": "TASK-RACE"}) + "\n", encoding="utf-8"
        )
        self._seed_running_state(heartbeat=self.h0)
        stale_writer = runtime_state.load_runtime_state(self.config)
        owner_state = runtime_state.load_runtime_state(self.config)
        pulses = []
        with patch.object(sv, "utc_now", return_value=self.h1):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        self.assertEqual(pulses, [self.h1])

        stale_writer["workers"]["run-race"] = {
            "run_id": "run-race",
            "status": "running",
            "queue_event_id": "evt-race",
        }
        stale_writer["queue"]["events"]["evt-race"] = {
            "event_id": "evt-race",
            "status": "started",
            "run_id": "run-race",
        }
        real_lock = sv.runtime_state_transaction_lock
        injected = [False]

        @contextmanager
        def racing_lock(lock_path):
            if not injected[0]:
                injected[0] = True
                # Concurrent stale writer finishes its save right before checkpoint acquires lock.
                runtime_state.save_runtime_state(self.config, stale_writer)
            with real_lock(lock_path):
                yield

        with (
            patch.object(sv, "utc_now", return_value=self.h2),
            patch.object(sv, "runtime_state_transaction_lock", side_effect=racing_lock),
        ):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)

        after = json.loads(self.state_path.read_text())
        self.assertTrue(injected[0])
        self.assertEqual(after["supervisor"]["last_heartbeat_at"], self.h2)
        self.assertEqual(after["supervisor"]["last_successful_loop_at"], self.prior_ok)
        self.assertIn("run-race", after["workers"])
        self.assertEqual(after["queue"]["events"]["evt-race"]["status"], "started")
        self.assertEqual(pulses, [self.h1, self.h2])

    def _run_once_context(self, stack, *, fake_utc_now, fake_monotonic, logged_lines, stage_side_effects=None, watch=False,
                          module=sv):
        stack.enter_context(patch.object(module, "_BOOT_RECONCILED", True))
        stack.enter_context(patch.object(module, "utc_now", side_effect=fake_utc_now))
        stack.enter_context(patch.object(module.time, "monotonic", side_effect=fake_monotonic))
        stack.enter_context(patch.object(module, "write_supervisor_pid"))
        stack.enter_context(patch.object(module, "load_discussion_planning_state", return_value={}))
        stack.enter_context(patch.object(module, "loaded_runtime_provenance", return_value={}))
        stack.enter_context(patch.object(module, "compute_mode_occupancy", return_value={}))
        stack.enter_context(patch.object(module, "continue_or_skip_empty"))
        stack.enter_context(patch.object(module, "expire_provider_dispatch_pauses", return_value=False))
        stack.enter_context(patch.object(module, "prune_stale_approvals", return_value=False))
        stack.enter_context(patch.object(module, "load_provider_report", return_value={}))
        stack.enter_context(patch.object(module, "auto_materialize_discussion_planning", return_value=False))
        stack.enter_context(patch.object(module, "check_control_plane", return_value=False))
        stack.enter_context(patch.object(module, "consume_human_continuation_approvals", return_value=False))
        stack.enter_context(
            patch.object(module.release_lease_integration, "process_release_lease_issuance", return_value=False)
        )
        stack.enter_context(patch.object(module, "reconcile_queue_records", return_value=False))
        stack.enter_context(patch.object(module, "prune_event_queue", return_value=False))
        stack.enter_context(patch.object(module, "check_branch_drift", return_value=False))
        stack.enter_context(patch.object(module, "trim_worker_history"))
        stack.enter_context(patch.object(module, "trim_seen_events"))
        stack.enter_context(patch.object(module, "prune_orphan_worktrees", return_value=False))
        stack.enter_context(patch.object(module, "maintain_worker_scratch", return_value=False))
        stack.enter_context(patch.object(module, "maybe_auto_commit_archive", return_value=False))
        stack.enter_context(patch.object(module, "refresh_dashboard_runtime_artifacts"))
        stack.enter_context(patch.object(module, "safe_load_approval_state", return_value={}))
        stack.enter_context(
            patch.object(module, "console_log", side_effect=lambda msg, **_kw: logged_lines.append(msg))
        )
        if watch:
            stack.enter_context(patch.object(module, "enqueue_runtime_events_enabled", return_value=True))
            stack.enter_context(patch.object(module, "run_scan", return_value=False))
        side_effects = stage_side_effects or {}
        for name in (
            "sync_coordination_files",
            "poll_workers",
            "reconcile_capacity_controller",
            "dispatch_ready_tasks",
            "process_queue",
            "sync_github_bus",
            "check_branch_drift",
        ):
            if name in side_effects:
                stack.enter_context(patch.object(module, name, side_effect=side_effects[name]))
            elif name != "check_branch_drift":
                stack.enter_context(patch.object(module, name, return_value=False))

    def test_run_once_start_lock_wait_t0_t200_t401_warns_and_preserves_timestamps(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [200.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        disk = json.loads(self.state_path.read_text())
        disk["supervisor"]["last_loop_started_at"] = "2025-12-31T23:55:00Z"
        self.state_path.write_text(json.dumps(disk))

        real_lock = runtime_state.runtime_state_transaction_lock
        delayed_once = [False]
        observed_stale = {}
        logged_lines = []

        @contextmanager
        def delayed_start_lock(lock_path):
            if not delayed_once[0] and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
                with real_lock(lock_path):
                    snap = json.loads(self.state_path.read_text())
                    now_iso = fake_utc_now()
                    observed_stale["disk_hb"] = snap["supervisor"]["last_heartbeat_at"]
                    observed_stale["age"] = sv.heartbeat_lag_seconds(
                        snap["supervisor"]["last_heartbeat_at"], now_iso
                    )
                    observed_stale["health"] = supervisor_watchdog.evaluate_supervisor_health(
                        snap,
                        self.pid,
                        True,
                        datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                        {"heartbeat_stale_seconds": 360.0},
                    )
                    yield
                return
            with real_lock(lock_path):
                yield

        def advance_nine_seconds(*_args, **_kwargs):
            clock[0] = 410.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "runtime_state_transaction_lock", side_effect=delayed_start_lock)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"sync_coordination_files": advance_nine_seconds},
            )
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(observed_stale["disk_hb"], "2026-01-01T00:00:00Z")
        self.assertEqual(observed_stale["age"], 401.0)
        self.assertFalse(observed_stale["health"]["healthy"])
        self.assertEqual(observed_stale["health"]["reason"], "stale_heartbeat")
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["last_loop_started_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_loop_finished_at"], "2026-01-01T00:06:50Z")
        self.assertEqual(final_sup["last_successful_loop_at"], "2026-01-01T00:06:50Z")
        self.assertEqual(final_sup["last_loop_duration_ms"], 210000)
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:06:50Z")

    def test_run_once_end_lock_wait_t200_t601_warns_preserves_duration_and_chains_next_loop(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_lock = runtime_state.runtime_state_transaction_lock
        delayed_once = [False]
        observed_stale = {}
        logged_lines = []

        @contextmanager
        def delayed_end_lock(lock_path):
            if not delayed_once[0] and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 601.0
                with real_lock(lock_path):
                    snap = json.loads(self.state_path.read_text())
                    now_iso = fake_utc_now()
                    observed_stale["disk_hb"] = snap["supervisor"]["last_heartbeat_at"]
                    observed_stale["age"] = sv.heartbeat_lag_seconds(
                        snap["supervisor"]["last_heartbeat_at"], now_iso
                    )
                    observed_stale["health"] = supervisor_watchdog.evaluate_supervisor_health(
                        snap,
                        self.pid,
                        True,
                        datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                        {"heartbeat_stale_seconds": 360.0},
                    )
                    yield
                return
            with real_lock(lock_path):
                yield

        def advance_post_checkpoint(*_args, **_kwargs):
            clock[0] = 200.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "runtime_state_transaction_lock", side_effect=delayed_end_lock)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"check_branch_drift": advance_post_checkpoint},
            )
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(observed_stale["disk_hb"], "2026-01-01T00:03:20Z")
        self.assertEqual(observed_stale["age"], 401.0)
        self.assertFalse(observed_stale["health"]["healthy"])
        self.assertEqual(observed_stale["health"]["reason"], "stale_heartbeat")
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["last_loop_started_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(final_sup["last_loop_finished_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_successful_loop_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_loop_duration_ms"], 200000)
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:10:01Z")

        # Next loop immediately starting at t=601 sees 0.0s lag and no warning.
        next_logged = []
        with ExitStack() as stack:
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=next_logged,
            )
            sv.run_once(self.config, watch=False, once=True)
        self.assertTrue(any("lag=0.0s" in line for line in next_logged), next_logged)
        self.assertFalse(
            any("WARNING heartbeat lag exceeded threshold" in line for line in next_logged),
            next_logged,
        )

    def test_run_once_start_lock_wait_with_watch_run_scan_keeps_published_heartbeat_for_checkpoint(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [200.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        disk = json.loads(self.state_path.read_text())
        disk["supervisor"]["last_loop_started_at"] = "2025-12-31T23:55:00Z"
        self.state_path.write_text(json.dumps(disk))

        real_lock = runtime_state.runtime_state_transaction_lock
        delayed_once = [False]
        checkpoint_heartbeats = []
        logged_lines = []

        @contextmanager
        def delayed_start_lock(lock_path):
            if not delayed_once[0] and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
            with real_lock(lock_path):
                yield

        def advance_sync(*_args, **_kwargs):
            clock[0] = 471.0
            return False

        def record_after_sync(*_args, **_kwargs):
            snap = json.loads(self.state_path.read_text())
            checkpoint_heartbeats.append(snap["supervisor"]["last_heartbeat_at"])
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "runtime_state_transaction_lock", side_effect=delayed_start_lock)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                watch=True,
                stage_side_effects={
                    "sync_coordination_files": advance_sync,
                    "poll_workers": record_after_sync,
                },
            )
            sv.run_once(self.config, watch=True, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(checkpoint_heartbeats, ["2026-01-01T00:07:51Z"])
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])

    def test_run_once_degraded_end_lock_wait_publishes_in_lock_heartbeat(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_lock = runtime_state.runtime_state_transaction_lock
        delayed_once = [False]
        logged_lines = []

        @contextmanager
        def delayed_end_lock(lock_path):
            if not delayed_once[0] and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
            with real_lock(lock_path):
                yield

        def fail_post_checkpoint(*_args, **_kwargs):
            clock[0] = 200.0
            raise RuntimeError("boom")

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "runtime_state_transaction_lock", side_effect=delayed_end_lock)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"check_branch_drift": fail_post_checkpoint},
            )
            with self.assertRaisesRegex(RuntimeError, "boom"):
                sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["lifecycle"], "degraded")
        self.assertEqual(final_sup["last_loop_started_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(final_sup["last_loop_finished_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_loop_duration_ms"], 200000)
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:06:41Z")
        self.assertEqual(final_sup["last_successful_loop_at"], self.prior_ok)

        # Recovery loop 180s later at t=581 sees 180.0s lag, emits no duplicate warning,
        # restores lifecycle to running, and updates last_successful_loop_at.
        clock[0] = 581.0
        recovery_logged = []
        with ExitStack() as stack:
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=recovery_logged,
            )
            sv.run_once(self.config, watch=False, once=True)
        self.assertTrue(any("lag=180.0s" in line for line in recovery_logged), recovery_logged)
        self.assertFalse(
            any("WARNING heartbeat lag exceeded threshold" in line for line in recovery_logged),
            recovery_logged,
        )
        recovered_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(recovered_sup["lifecycle"], "running")
        self.assertEqual(recovered_sup["last_successful_loop_at"], "2026-01-01T00:09:41Z")

    def test_run_once_start_write_delay_before_atomic_replace_warns_401s(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [200.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        disk = json.loads(self.state_path.read_text())
        disk["supervisor"]["last_loop_started_at"] = "2025-12-31T23:55:00Z"
        self.state_path.write_text(json.dumps(disk))

        real_write_json = runtime_state.write_runtime_state
        delayed_once = [False]
        write_count = [0]
        observed_stale = {}
        logged_lines = []

        def delayed_start_write(path, payload):
            if Path(path) == self.state_path:
                write_count[0] += 1
            if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                delayed_once[0] = True
                # Stall before atomic replace until t=401; readers still see H0.
                clock[0] = 401.0
                snap = json.loads(self.state_path.read_text())
                now_iso = fake_utc_now()
                observed_stale["disk_hb"] = snap["supervisor"]["last_heartbeat_at"]
                observed_stale["age"] = sv.heartbeat_lag_seconds(
                    snap["supervisor"]["last_heartbeat_at"], now_iso
                )
                observed_stale["health"] = supervisor_watchdog.evaluate_supervisor_health(
                    snap,
                    self.pid,
                    True,
                    datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                    {"heartbeat_stale_seconds": 360.0},
                )
            return real_write_json(path, payload)

        def advance_to_410(*_args, **_kwargs):
            clock[0] = 410.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "write_runtime_state", side_effect=delayed_start_write)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"sync_coordination_files": advance_to_410},
            )
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(write_count[0], 2)
        self.assertEqual(observed_stale["disk_hb"], "2026-01-01T00:00:00Z")
        self.assertEqual(observed_stale["age"], 401.0)
        self.assertFalse(observed_stale["health"]["healthy"])
        self.assertEqual(observed_stale["health"]["reason"], "stale_heartbeat")
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["last_loop_started_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_loop_finished_at"], "2026-01-01T00:06:50Z")
        self.assertEqual(final_sup["last_successful_loop_at"], "2026-01-01T00:06:50Z")
        self.assertEqual(final_sup["last_loop_duration_ms"], 210000)

    def test_run_once_start_write_delay_second_half_exceeds_threshold(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [200.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        # Previous heartbeat H150; write stamps H200 but replace only completes at t=350; loop ends at t=500.
        self._seed_running_state(heartbeat="2026-01-01T00:02:30Z")
        disk = json.loads(self.state_path.read_text())
        disk["supervisor"]["last_loop_started_at"] = "2025-12-31T23:55:00Z"
        self.state_path.write_text(json.dumps(disk))

        real_write_json = runtime_state.write_runtime_state
        delayed_once = [False]
        logged_lines = []

        def delayed_start_write(path, payload):
            if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 350.0
            return real_write_json(path, payload)

        def advance_to_500(*_args, **_kwargs):
            clock[0] = 500.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "write_runtime_state", side_effect=delayed_start_write)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
            )
            # The first stage that is followed by a checkpoint.
            stack.enter_context(patch.object(sv, "load_provider_report", side_effect=advance_to_500))
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        # First half: V350 - H150 = 200s; second half: V500 - H200 = 300s.
        self.assertIn("300.0s > 240.0s", warnings[0])

    def test_checkpoint_write_delay_before_atomic_replace_warns_and_allows_next_checkpoint(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_write_json = sv.write_runtime_state
        delayed_once = [False]
        write_count = [0]
        observed_stale = {}
        next_cp_disk_hb = []
        logged_lines = []

        def delayed_cp_write(path, payload):
            if Path(path) == self.state_path:
                write_count[0] += 1
            if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
                snap = json.loads(self.state_path.read_text())
                now_iso = fake_utc_now()
                observed_stale["disk_hb"] = snap["supervisor"]["last_heartbeat_at"]
                observed_stale["age"] = sv.heartbeat_lag_seconds(
                    snap["supervisor"]["last_heartbeat_at"], now_iso
                )
                observed_stale["health"] = supervisor_watchdog.evaluate_supervisor_health(
                    snap,
                    self.pid,
                    True,
                    datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                    {"heartbeat_stale_seconds": 360.0},
                )
            return real_write_json(path, payload)

        def advance_sync(*_args, **_kwargs):
            clock[0] = 200.0
            return False

        def advance_poll(*_args, **_kwargs):
            # After first checkpoint stamped H200 (visible at t=401), advance to t=471 so next checkpoint fires.
            clock[0] = 471.0
            return False

        def record_after_poll(*_args, **_kwargs):
            next_cp_disk_hb.append(json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"])
            clock[0] = 480.0
            return False

        with ExitStack() as stack:
            stack.enter_context(patch.object(sv, "write_runtime_state", side_effect=delayed_cp_write))
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={
                    "sync_coordination_files": advance_sync,
                    "poll_workers": advance_poll,
                    "reconcile_capacity_controller": record_after_poll,
                },
            )
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(write_count[0], 2)
        self.assertEqual(observed_stale["disk_hb"], "2026-01-01T00:00:00Z")
        self.assertEqual(observed_stale["age"], 401.0)
        self.assertFalse(observed_stale["health"]["healthy"])
        self.assertEqual(observed_stale["health"]["reason"], "stale_heartbeat")
        # Subsequent checkpoint in the same loop succeeded because owner matched disk H200.
        self.assertEqual(next_cp_disk_hb, ["2026-01-01T00:07:51Z"])
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])

    def test_run_once_success_end_write_delay_warns_and_chains_cross_loop(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_write_json = runtime_state.write_runtime_state
        delayed_once = [False]
        write_count = [0]
        logged_lines = []

        def delayed_end_write(path, payload):
            if Path(path) == self.state_path:
                write_count[0] += 1
            if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 601.0
            return real_write_json(path, payload)

        def advance_post_checkpoint(*_args, **_kwargs):
            clock[0] = 200.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "write_runtime_state", side_effect=delayed_end_write)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"check_branch_drift": advance_post_checkpoint},
            )
            sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(write_count[0], 2)
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["last_loop_duration_ms"], 200000)
        self.assertEqual(final_sup["last_successful_loop_at"], "2026-01-01T00:03:20Z")
        # No second blind write: disk honestly retains H200.
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:03:20Z")

        # Next loop at t=781 warns 581.0s because disk genuinely held H200.
        clock[0] = 781.0
        next_logged = []
        with ExitStack() as stack:
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=next_logged,
            )
            sv.run_once(self.config, watch=False, once=True)
        next_warnings = [line for line in next_logged if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(next_warnings), 1, next_logged)
        self.assertIn("581.0s > 240.0s", next_warnings[0])

    def test_run_once_degraded_end_write_delay_warns_and_chains_cross_loop(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_write_json = runtime_state.write_runtime_state
        delayed_once = [False]
        write_count = [0]
        logged_lines = []

        def delayed_end_write(path, payload):
            if Path(path) == self.state_path:
                write_count[0] += 1
            if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                delayed_once[0] = True
                clock[0] = 401.0
            return real_write_json(path, payload)

        def fail_post_checkpoint(*_args, **_kwargs):
            clock[0] = 200.0
            raise RuntimeError("boom")

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "write_runtime_state", side_effect=delayed_end_write)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"check_branch_drift": fail_post_checkpoint},
            )
            with self.assertRaisesRegex(RuntimeError, "boom"):
                sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(delayed_once[0])
        self.assertEqual(write_count[0], 2)
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        final_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(final_sup["lifecycle"], "degraded")
        self.assertEqual(final_sup["last_loop_finished_at"], "2026-01-01T00:03:20Z")
        self.assertEqual(final_sup["last_loop_duration_ms"], 200000)
        self.assertEqual(final_sup["last_successful_loop_at"], self.prior_ok)
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:03:20Z")

        clock[0] = 581.0
        recovery_logged = []
        with ExitStack() as stack:
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=recovery_logged,
            )
            sv.run_once(self.config, watch=False, once=True)
        recovery_warnings = [line for line in recovery_logged if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(recovery_warnings), 1, recovery_logged)
        self.assertIn("381.0s > 240.0s", recovery_warnings[0])

    def test_write_failures_do_not_cut_heartbeat_gap(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

        # Case 1: Start write fails at t=200 -> disk stays H0 -> next loop at t=401 warns 401.0s.
        with self.subTest(case="start_write_failure"):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [200.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(runtime_state, "write_runtime_state", side_effect=OSError("disk full"))
                )
                self._run_once_context(
                    stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=[]
                )
                with self.assertRaisesRegex(OSError, "disk full"):
                    sv.run_once(self.config, watch=False, once=True)
            self.assertEqual(
                json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"],
                "2026-01-01T00:00:00Z",
            )
            clock[0] = 401.0
            next_logged = []
            with ExitStack() as stack:
                self._run_once_context(
                    stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=next_logged
                )
                sv.run_once(self.config, watch=False, once=True)
            warnings = [line for line in next_logged if "WARNING heartbeat lag exceeded threshold" in line]
            self.assertEqual(len(warnings), 1, next_logged)
            self.assertIn("401.0s > 240.0s", warnings[0])

        # Case 2: Checkpoint write fails at t=200 -> owner and pulses stay at H0 -> the loop goes on and its end at t=401 warns 401.0s.
        with self.subTest(case="checkpoint_write_failure"):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            owner_state = runtime_state.load_runtime_state(self.config)
            pulses = []
            clock[0] = 200.0
            with (
                patch.object(sv, "utc_now", side_effect=fake_utc_now),
                patch.object(sv, "write_runtime_state", side_effect=OSError("fsync failed")),
            ):
                sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
            self.assertEqual(owner_state["supervisor"]["last_heartbeat_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(pulses, [])

            clock[0] = 0.0
            logged_lines = []

            def advance_sync(*_args, **_kwargs):
                clock[0] = 200.0
                return False

            def fail_cp_write(_path, _payload):
                # Stall before failing atomic replace until t=401; the end must see a 401.0s gap.
                clock[0] = 401.0
                raise OSError("cp fail")

            with ExitStack() as stack:
                stack.enter_context(patch.object(sv, "write_runtime_state", side_effect=fail_cp_write))
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects={"sync_coordination_files": advance_sync},
                )
                sv.run_once(self.config, watch=False, once=True)
            self.assertTrue(any("not published: OSError: cp fail" in line for line in logged_lines), logged_lines)
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            self.assertEqual(len(warnings), 1, logged_lines)
            self.assertIn("401.0s > 240.0s", warnings[0])

        # Case 3: Success end write fails at t=200 -> falls into degraded endpoint at t=601 and warns 401.0s.
        with self.subTest(case="success_end_write_failure"):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            real_write_json = runtime_state.write_runtime_state
            failed_once = [False]
            logged_lines = []

            def fail_success_end(path, payload):
                if not failed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                    failed_once[0] = True
                    clock[0] = 601.0
                    raise OSError("replace failed")
                return real_write_json(path, payload)

            def advance_to_200(*_args, **_kwargs):
                clock[0] = 200.0
                return False

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(runtime_state, "write_runtime_state", side_effect=fail_success_end)
                )
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects={"check_branch_drift": advance_to_200},
                )
                with self.assertRaisesRegex(OSError, "replace failed"):
                    sv.run_once(self.config, watch=False, once=True)

            self.assertTrue(failed_once[0])
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            self.assertEqual(len(warnings), 1, logged_lines)
            self.assertIn("401.0s > 240.0s", warnings[0])

    def test_write_delay_exact_240_and_360_threshold_boundaries(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        cases = (
            (240.0, False, True, "healthy"),
            (241.0, True, True, "healthy"),
            (360.0, True, True, "healthy"),
            (361.0, True, False, "stale_heartbeat"),
        )

        def run_case(delay_seconds, expect_warn, expect_healthy, expect_reason):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            disk = json.loads(self.state_path.read_text())
            disk["supervisor"]["last_loop_started_at"] = "2025-12-31T23:55:00Z"
            # The loop before ended with the heartbeat it published; only the next one's start is delayed.
            disk["supervisor"]["last_loop_finished_at"] = "2026-01-01T00:00:00Z"
            self.state_path.write_text(json.dumps(disk))
            clock = [200.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            real_write_json = runtime_state.write_runtime_state
            delayed_once = [False]
            observed_health = {}
            logged_lines = []

            def delayed_start_write(path, payload):
                if not delayed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                    delayed_once[0] = True
                    clock[0] = delay_seconds
                    snap = json.loads(self.state_path.read_text())
                    now_iso = fake_utc_now()
                    observed_health["result"] = supervisor_watchdog.evaluate_supervisor_health(
                        snap,
                        self.pid,
                        True,
                        datetime.fromisoformat(now_iso.replace("Z", "+00:00")),
                        {"heartbeat_stale_seconds": 360.0},
                    )
                return real_write_json(path, payload)

            def advance_finish(*_args, **_kwargs):
                clock[0] = delay_seconds + 10.0
                return False

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(runtime_state, "write_runtime_state", side_effect=delayed_start_write)
                )
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects={"sync_coordination_files": advance_finish},
                )
                sv.run_once(self.config, watch=False, once=True)

            self.assertTrue(delayed_once[0])
            self.assertEqual(observed_health["result"]["healthy"], expect_healthy)
            self.assertEqual(observed_health["result"]["reason"], expect_reason)
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            if expect_warn:
                self.assertEqual(len(warnings), 1, logged_lines)
                self.assertIn(f"{delay_seconds:.1f}s > 240.0s", warnings[0])
            else:
                self.assertEqual(warnings, [], logged_lines)

        for delay_seconds, expect_warn, expect_healthy, expect_reason in cases:
            with self.subTest(delay_seconds=delay_seconds):
                run_case(delay_seconds, expect_warn, expect_healthy, expect_reason)

    def test_save_supervisor_heartbeat_state_does_not_overwrite_stopping_or_new_pid(self):
        cases = (
            ("stopping", {"lifecycle": "stopping", "last_heartbeat_at": self.h1}),
            ("new_pid", {"pid": self.pid + 1000, "started_at": self.h1, "last_heartbeat_at": self.h1}),
        )
        for label, change in cases:
            with self.subTest(label=label):
                self.state_path.unlink(missing_ok=True)
                owner_state = self._seed_running_state(heartbeat=self.h0)
                real_lock = runtime_state.runtime_state_transaction_lock
                raced_snapshot = {}

                @contextmanager
                def racing_lock(
                    lock_path,
                    _real_lock=real_lock,
                    _change=change,
                    _raced_snapshot=raced_snapshot,
                ):
                    with _real_lock(lock_path):
                        disk = json.loads(self.state_path.read_text())
                        disk["supervisor"].update(_change)
                        self.state_path.write_text(json.dumps(disk))
                        _raced_snapshot["supervisor"] = disk["supervisor"]
                        yield

                with (
                    patch.object(sv, "utc_now", return_value=self.h2),
                    patch.object(runtime_state, "runtime_state_transaction_lock", side_effect=racing_lock),
                ):
                    published = sv._save_supervisor_heartbeat_state(self.config, owner_state)

                after_sup = json.loads(self.state_path.read_text())["supervisor"]
                self.assertEqual(after_sup["last_heartbeat_at"], self.h1)
                self.assertEqual(after_sup["lifecycle"], change.get("lifecycle", "running"))
                self.assertEqual(after_sup["pid"], change.get("pid", self.pid))
                self.assertEqual(published.written_at, self.h1)
                self.assertFalse(published.published)
                self.assertIsNone(published.visible_at)
                self.assertNotIn(runtime_state.PUBLISH_HEARTBEAT_CLOCK_KEY, owner_state)

    def test_v18_checkpoint_h401_then_stage_error_and_degraded_write_failure_warns_once(self):
        # H0 -> t=401 checkpoint succeeds (H401) -> t=410 stage raises RuntimeError ->
        # degraded write fails with OSError -> t=590 recovery loop.
        # Loop 1 must propagate RuntimeError (not OSError), emit exactly one 401.0s warning,
        # and leave disk at H401. Loop 2 at t=590 sees 189.0s lag, 0 warnings, and recovers.
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_write_json = runtime_state.write_runtime_state
        logged_lines = []
        degraded_write_attempted = [False]

        def advance_to_401(*_args, **_kwargs):
            clock[0] = 401.0
            return False

        def fail_at_410(*_args, **_kwargs):
            # Confirm checkpoint H401 is already on disk before raising.
            snap = json.loads(self.state_path.read_text())["supervisor"]
            self.assertEqual(snap["last_heartbeat_at"], "2026-01-01T00:06:41Z")
            clock[0] = 410.0
            raise RuntimeError("stage boom at 410")

        def fail_degraded_write(path, payload):
            if Path(path) == self.state_path and payload.get("supervisor", {}).get("lifecycle") == "degraded":
                degraded_write_attempted[0] = True
                raise OSError("degraded disk full")
            return real_write_json(path, payload)

        with ExitStack() as stack:
            stack.enter_context(patch.object(runtime_state, "write_runtime_state", side_effect=fail_degraded_write))
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={
                    "sync_coordination_files": advance_to_401,
                    "poll_workers": fail_at_410,
                },
            )
            with self.assertRaisesRegex(RuntimeError, "stage boom at 410"):
                sv.run_once(self.config, watch=False, once=True)

        self.assertTrue(degraded_write_attempted[0])
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("401.0s > 240.0s", warnings[0])
        disk_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(disk_sup["last_heartbeat_at"], "2026-01-01T00:06:41Z")
        self.assertEqual(disk_sup["lifecycle"], "running")

        # Recovery loop at t=590 sees 189.0s lag, emits no warning, restores running & success timestamp.
        clock[0] = 590.0
        recovery_logged = []
        with ExitStack() as stack:
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=recovery_logged,
            )
            sv.run_once(self.config, watch=False, once=True)
        self.assertTrue(any("lag=189.0s" in line for line in recovery_logged), recovery_logged)
        self.assertFalse(
            any("WARNING heartbeat lag exceeded threshold" in line for line in recovery_logged),
            recovery_logged,
        )
        recovered_sup = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(recovered_sup["lifecycle"], "running")
        self.assertEqual(recovered_sup["last_successful_loop_at"], "2026-01-01T00:09:50Z")

    def test_v18_success_end_published_then_post_end_error_preserves_published_receipt(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        cases = (
            ("approval_read_242_degraded_ok", "safe_load_approval_state", 242.0, False, None, None),
            ("dashboard_refresh_242_degraded_ok", "refresh_dashboard_runtime_artifacts", 242.0, False, None, None),
            ("approval_read_242_degraded_fail", "safe_load_approval_state", 242.0, True, None, None),
            ("approval_read_500_degraded_ok", "safe_load_approval_state", 500.0, False, "261.0s > 240.0s", None),
            ("approval_read_500_degraded_fail", "safe_load_approval_state", 500.0, True, None, "361.0s > 240.0s"),
        )

        def run_case(failing_hook, fail_at, fail_degraded, expect_warn_1, expect_warn_2):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            real_write_json = runtime_state.write_runtime_state
            logged_lines = []
            hook_called = [False]
            degraded_failed = [False]

            def advance_to_239(*_args, **_kwargs):
                clock[0] = 239.0
                return False

            def fail_after_publish(*_args, **_kwargs):
                if (
                    not hook_called[0]
                    and json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"]
                    == "2026-01-01T00:03:59Z"
                ):
                    hook_called[0] = True
                    clock[0] = fail_at
                    raise OSError(f"{failing_hook} transient io error")
                return {} if failing_hook == "safe_load_approval_state" else None

            def maybe_fail_degraded(path, payload):
                if (
                    fail_degraded
                    and Path(path) == self.state_path
                    and payload.get("supervisor", {}).get("lifecycle") == "degraded"
                ):
                    degraded_failed[0] = True
                    raise OSError("degraded write boom")
                return real_write_json(path, payload)

            with ExitStack() as stack:
                stack.enter_context(patch.object(runtime_state, "write_runtime_state", side_effect=maybe_fail_degraded))
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects={"check_branch_drift": advance_to_239},
                )
                stack.enter_context(patch.object(sv, failing_hook, side_effect=fail_after_publish))
                with self.assertRaisesRegex(OSError, f"{failing_hook} transient io error"):
                    sv.run_once(self.config, watch=False, once=True)

            self.assertTrue(hook_called[0])
            if fail_degraded:
                self.assertTrue(degraded_failed[0])
                self.assertEqual(
                    json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"],
                    "2026-01-01T00:03:59Z",
                )
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            if expect_warn_1 is None:
                self.assertEqual(warnings, [], logged_lines)
            else:
                self.assertEqual(len(warnings), 1, logged_lines)
                self.assertIn(expect_warn_1, warnings[0])

            if expect_warn_2 is not None:
                clock[0] = 600.0
                next_logged = []
                with ExitStack() as stack:
                    self._run_once_context(
                        stack,
                        fake_utc_now=fake_utc_now,
                        fake_monotonic=fake_monotonic,
                        logged_lines=next_logged,
                    )
                    sv.run_once(self.config, watch=False, once=True)
                next_warnings = [
                    line for line in next_logged if "WARNING heartbeat lag exceeded threshold" in line
                ]
                self.assertEqual(len(next_warnings), 1, next_logged)
                self.assertIn(expect_warn_2, next_warnings[0])

        for label, failing_hook, fail_at, fail_degraded, expect_warn_1, expect_warn_2 in cases:
            with self.subTest(case=label):
                run_case(failing_hook, fail_at, fail_degraded, expect_warn_1, expect_warn_2)

    def test_v18_publish_point_before_and_after_failure_matrix(self):
        # Verify every publish point (start, checkpoint, success_end, degraded_end)
        # failing BEFORE atomic replace vs AFTER atomic replace returns (post-write step).
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        matrix = (
            ("start", "before", "2026-01-01T00:00:00Z", None, "401.0s > 240.0s"),
            ("start", "after", "2026-01-01T00:03:20Z", "401.0s > 240.0s", None),
            ("checkpoint", "before", "2026-01-01T00:06:41Z", "401.0s > 240.0s", None),
            ("checkpoint", "after", "2026-01-01T00:06:41Z", "401.0s > 240.0s", None),
            ("success_end", "before", "2026-01-01T00:10:01Z", "401.0s > 240.0s", None),
            ("success_end", "after", "2026-01-01T00:10:01Z", "401.0s > 240.0s", None),
            ("degraded_end", "before", "2026-01-01T00:00:00Z", None, "401.0s > 240.0s"),
            ("degraded_end", "after", "2026-01-01T00:03:20Z", "401.0s > 240.0s", None),
        )

        def run_case(point, phase, expected_disk_hb, expect_warn_1, expect_warn_2):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0 if point in {"checkpoint", "success_end", "degraded_end"} else 200.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            real_write_json = runtime_state.write_runtime_state
            real_remember = runtime_state._remember_read_base
            logged_lines = []
            injected = [False]
            post_write_armed = [False]
            expected_err = "stage failure" if point == "degraded_end" else f"{point} {phase} error"

            def inject_write(path, payload):
                if Path(path) != self.state_path:
                    return real_write_json(path, payload)
                sup = payload.get("supervisor", {})
                is_target = (
                    (
                        point == "start"
                        and sup.get("lifecycle") == "running"
                        and sup.get("last_loop_finished_at") is None
                        and clock[0] == 200.0
                    )
                    or (
                        point == "success_end"
                        and sup.get("lifecycle") == "running"
                        and sup.get("last_loop_finished_at") is not None
                    )
                    or (point == "degraded_end" and sup.get("lifecycle") == "degraded")
                )
                if is_target and not injected[0]:
                    injected[0] = True
                    # The last stage has published H200 before the end is saved.
                    clock[0] = 601.0 if point == "success_end" else 401.0
                    if phase == "before":
                        raise OSError(expected_err)
                    real_write_json(path, payload)
                    post_write_armed[0] = True
                    return None
                return real_write_json(path, payload)

            def inject_post_save(*args, **kwargs):
                if phase == "after" and post_write_armed[0]:
                    post_write_armed[0] = False
                    raise OSError(expected_err)
                return real_remember(*args, **kwargs)

            def inject_cp_write(path, payload):
                if point == "checkpoint" and not injected[0]:
                    injected[0] = True
                    clock[0] = 401.0
                    if phase == "before":
                        raise OSError(expected_err)
                    real_write_json(path, payload)
                    post_write_armed[0] = True
                    return None
                return real_write_json(path, payload)

            def maybe_fail_after_cp(*_args, **_kwargs):
                if point == "checkpoint" and phase == "after" and post_write_armed[0]:
                    post_write_armed[0] = False
                    raise OSError(expected_err)
                return False

            stage_effects = {}
            if point == "checkpoint":
                stage_effects["sync_coordination_files"] = lambda *_a, **_kw: (
                    clock.__setitem__(0, 200.0) or False
                )
                stage_effects["poll_workers"] = maybe_fail_after_cp
            elif point == "success_end":
                stage_effects["check_branch_drift"] = lambda *_a, **_kw: (
                    clock.__setitem__(0, 200.0) or False
                )
            elif point == "degraded_end":

                def raise_stage(*_a, **_kw):
                    clock[0] = 200.0
                    raise RuntimeError("stage failure")

                stage_effects["check_branch_drift"] = raise_stage

            with ExitStack() as stack:
                stack.enter_context(patch.object(runtime_state, "write_runtime_state", side_effect=inject_write))
                stack.enter_context(
                    patch.object(runtime_state, "_remember_read_base", side_effect=inject_post_save)
                )
                stack.enter_context(patch.object(sv, "write_runtime_state", side_effect=inject_cp_write))
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects=stage_effects,
                )
                expected_cls = RuntimeError if point == "degraded_end" else OSError
                # The loop goes on without a checkpoint that could not be written.
                goes_on = (point, phase) == ("checkpoint", "before")
                with nullcontext() if goes_on else self.assertRaisesRegex(expected_cls, expected_err):
                    sv.run_once(self.config, watch=False, once=True)

            self.assertTrue(injected[0])
            self.assertFalse(post_write_armed[0])
            actual_disk_hb = json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"]
            self.assertEqual(actual_disk_hb, expected_disk_hb)
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            if expect_warn_1 is None:
                self.assertEqual(warnings, [], logged_lines)
            else:
                self.assertEqual(len(warnings), 1, logged_lines)
                self.assertIn(expect_warn_1, warnings[0])

            if expect_warn_2 is not None:
                clock[0] = 401.0
                next_logged = []
                with ExitStack() as stack:
                    self._run_once_context(
                        stack,
                        fake_utc_now=fake_utc_now,
                        fake_monotonic=fake_monotonic,
                        logged_lines=next_logged,
                    )
                    sv.run_once(self.config, watch=False, once=True)
                next_warnings = [
                    line for line in next_logged if "WARNING heartbeat lag exceeded threshold" in line
                ]
                self.assertEqual(len(next_warnings), 1, next_logged)
                self.assertIn(expect_warn_2, next_warnings[0])

        for point, phase, expected_disk_hb, expect_warn_1, expect_warn_2 in matrix:
            with self.subTest(point=point, phase=phase):
                run_case(point, phase, expected_disk_hb, expect_warn_1, expect_warn_2)

    def test_v18_same_second_fast_poll_handoff_and_cross_second_matrix(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        # Same-second fast-poll replay: loop 1 starts at 0.1, fails degraded at 0.2;
        # loop 2 starts at 0.3 and succeeds (both same-second finish and cross-second with checkpoint).

        def run_fast_poll(mode):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=int(clock[0]))).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            def fail_loop_1(*_args, **_kwargs):
                clock[0] = 0.2
                raise RuntimeError("fast poll fail")

            logged_1 = []
            clock[0] = 0.1
            with ExitStack() as stack:
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_1,
                    stage_side_effects={"check_branch_drift": fail_loop_1},
                )
                with self.assertRaisesRegex(RuntimeError, "fast poll fail"):
                    sv.run_once(self.config, watch=False, once=True, poll_interval=0.1)

            after_1 = json.loads(self.state_path.read_text())["supervisor"]
            self.assertEqual(after_1["lifecycle"], "degraded")
            self.assertEqual(after_1["last_loop_started_at"], "2026-01-01T00:00:00Z")
            seq_1 = after_1["last_loop_seq"]
            self.assertGreater(seq_1, 0)

            cp_seen = []

            def advance_and_check_cp(*_args, **_kwargs):
                clock[0] = 70.0
                return False

            def verify_cp(*_args, **_kwargs):
                cp_seen.append(json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"])
                clock[0] = 120.0
                return False

            logged_2 = []
            clock[0] = 0.3
            stage_effects = (
                {
                    "sync_coordination_files": advance_and_check_cp,
                    "poll_workers": verify_cp,
                }
                if mode == "cross_second_with_checkpoint"
                else {}
            )
            with ExitStack() as stack:
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_2,
                    stage_side_effects=stage_effects,
                )
                sv.run_once(self.config, watch=False, once=True, poll_interval=0.1)

            after_2 = json.loads(self.state_path.read_text())["supervisor"]
            self.assertGreater(after_2["last_loop_seq"], seq_1)
            self.assertEqual(after_2["lifecycle"], "running")
            self.assertIsNone(after_2["last_loop_error"])
            self.assertEqual(after_2["last_loop_started_at"], "2026-01-01T00:00:00Z")
            if mode == "same_second_finish":
                self.assertEqual(after_2["last_loop_duration_ms"], 0)
                self.assertEqual(after_2["last_successful_loop_at"], "2026-01-01T00:00:00Z")
                self.assertEqual(after_2["last_loop_finished_at"], "2026-01-01T00:00:00Z")
            else:
                self.assertEqual(cp_seen, ["2026-01-01T00:01:10Z"])
                self.assertEqual(after_2["last_loop_duration_ms"], 120000)
                self.assertEqual(after_2["last_successful_loop_at"], "2026-01-01T00:02:00Z")
                self.assertEqual(after_2["last_loop_finished_at"], "2026-01-01T00:02:00Z")

        for mode in ("same_second_finish", "cross_second_with_checkpoint"):
            with self.subTest(mode=mode):
                run_fast_poll(mode)

        # Parameterized merge/protection matrix across same_second vs cross_second
        # x legacy_disk vs sequenced x (degraded_recovery, stale_writer_blocked, stopping_protected).
        for timing in ("same_second", "cross_second"):
            loop1_ts = "2026-01-01T00:00:00Z"
            loop2_ts = "2026-01-01T00:00:00Z" if timing == "same_second" else "2026-01-01T00:00:01Z"
            for disk_mode in ("legacy_disk", "sequenced"):
                seq1 = 0 if disk_mode == "legacy_disk" else 5
                seq2 = seq1 + 1

                with self.subTest(timing=timing, disk_mode=disk_mode, scenario="degraded_recovery"):
                    disk = runtime_state.default_state()
                    disk["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "degraded",
                            "last_loop_started_at": loop1_ts,
                            "last_loop_seq": seq1,
                            "last_heartbeat_at": loop1_ts,
                            "last_loop_error": "RuntimeError: old",
                        }
                    )
                    if disk_mode == "legacy_disk":
                        disk["supervisor"].pop("last_loop_seq", None)
                    mem = runtime_state.default_state()
                    mem[runtime_state.READ_BASE_KEY] = {
                        "supervisor": dict(disk["supervisor"]),
                        "handoff_blocks": {},
                        "open_workers": [],
                    }
                    mem["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "running",
                            "last_loop_started_at": loop2_ts,
                            "last_loop_seq": seq2,
                            "last_heartbeat_at": loop2_ts,
                            "last_loop_finished_at": loop2_ts,
                            "last_successful_loop_at": loop2_ts,
                            "last_loop_error": None,
                        }
                    )
                    merged = runtime_state.merge_runtime_states(disk, mem)
                    self.assertEqual(merged["supervisor"]["lifecycle"], "running")
                    self.assertEqual(merged["supervisor"]["last_loop_seq"], seq2)
                    self.assertIsNone(merged["supervisor"]["last_loop_error"])
                    self.assertEqual(merged["supervisor"]["last_successful_loop_at"], loop2_ts)

                with self.subTest(timing=timing, disk_mode=disk_mode, scenario="stale_writer_blocked"):
                    disk = runtime_state.default_state()
                    disk["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "running",
                            "last_loop_started_at": loop2_ts,
                            "last_loop_seq": seq2,
                            "last_heartbeat_at": loop2_ts,
                            "last_successful_loop_at": loop2_ts,
                        }
                    )
                    stale = runtime_state.default_state()
                    stale["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "degraded",
                            "last_loop_started_at": loop1_ts,
                            "last_loop_seq": seq1,
                            "last_heartbeat_at": loop1_ts,
                            "last_loop_error": "stale",
                        }
                    )
                    if disk_mode == "legacy_disk":
                        stale["supervisor"].pop("last_loop_seq", None)
                    merged = runtime_state.merge_runtime_states(disk, stale)
                    self.assertEqual(merged["supervisor"]["lifecycle"], "running")
                    self.assertEqual(merged["supervisor"]["last_loop_seq"], seq2)
                    self.assertIsNone(merged["supervisor"]["last_loop_error"])

                with self.subTest(timing=timing, disk_mode=disk_mode, scenario="stopping_protected"):
                    disk = runtime_state.default_state()
                    disk["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "stopping",
                            "last_loop_started_at": loop1_ts,
                            "last_loop_seq": seq1,
                            "last_heartbeat_at": loop1_ts,
                        }
                    )
                    if disk_mode == "legacy_disk":
                        disk["supervisor"].pop("last_loop_seq", None)
                    mem = runtime_state.default_state()
                    mem["supervisor"].update(
                        {
                            "pid": self.pid,
                            "lifecycle": "running",
                            "last_loop_started_at": loop2_ts,
                            "last_loop_seq": seq2,
                            "last_heartbeat_at": loop2_ts,
                        }
                    )
                    merged = runtime_state.merge_runtime_states(disk, mem)
                    self.assertEqual(merged["supervisor"]["lifecycle"], "stopping")
                    self.assertEqual(merged["supervisor"]["last_loop_seq"], seq1)

        # Stale loop-1 checkpoint (same second, lower seq) must abort without touching disk or owner.
        self.state_path.unlink(missing_ok=True)
        owner_state = self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        owner_state["supervisor"]["last_loop_started_at"] = "2026-01-01T00:00:00Z"
        owner_state["supervisor"]["last_loop_seq"] = 1
        disk = json.loads(self.state_path.read_text())
        disk["supervisor"]["last_loop_started_at"] = "2026-01-01T00:00:00Z"
        disk["supervisor"]["last_loop_seq"] = 2
        disk["supervisor"]["last_heartbeat_at"] = "2026-01-01T00:00:00Z"
        self.state_path.write_text(json.dumps(disk))
        pulses = []
        with patch.object(sv, "utc_now", return_value="2026-01-01T00:02:00Z"):
            sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
        self.assertEqual(pulses, [])
        self.assertEqual(owner_state["supervisor"]["last_heartbeat_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(json.loads(self.state_path.read_text())["supervisor"]["last_loop_seq"], 2)

        # Stale loop-2 start snapshot cannot erase same-second last_successful_loop_at.
        disk_done = runtime_state.default_state()
        disk_done["supervisor"].update(
            {
                "pid": self.pid,
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:00:00Z",
                "last_loop_seq": 2,
                "last_finished_loop_seq": 2,
                "last_loop_finished_at": "2026-01-01T00:00:00Z",
                "last_successful_loop_at": "2026-01-01T00:00:00Z",
                "last_heartbeat_at": "2026-01-01T00:00:00Z",
            }
        )
        stale_start = runtime_state.default_state()
        stale_start["supervisor"].update(
            {
                "pid": self.pid,
                "lifecycle": "running",
                "last_loop_started_at": "2026-01-01T00:00:00Z",
                "last_loop_seq": 2,
                "last_finished_loop_seq": 1,
                "last_loop_finished_at": None,
                "last_successful_loop_at": "2025-12-31T23:59:59Z",
                "last_heartbeat_at": "2026-01-01T00:00:00Z",
            }
        )
        merged_ok = runtime_state.merge_runtime_states(disk_done, stale_start)
        self.assertEqual(merged_ok["supervisor"]["last_successful_loop_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(merged_ok["supervisor"]["last_loop_finished_at"], "2026-01-01T00:00:00Z")

    def _v23_clock(self, start_seconds):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [float(start_seconds)]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=int(clock[0]))).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        return clock, fake_utc_now, fake_monotonic

    def _v23_seed_exited_incarnation(self):
        """A former supervisor with this very PID exited normally: stopping, its own start and loop number."""
        state = self._seed_running_state(heartbeat=self.h0)
        state["supervisor"].update(
            {"lifecycle": "stopping", "last_loop_seq": 7, "last_heartbeat_at": "2026-01-01T00:01:00Z"}
        )
        runtime_state.save_runtime_state(self.config, state)
        disk = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual((disk["lifecycle"], disk["last_loop_seq"]), ("stopping", 7))

    def test_v23_pid_reuse_takeover_publishes_and_old_rounds_stay_dead(self):
        # (case, takes the singleton lock and bootstraps first) -> what the loop after it may publish.
        for case, bootstraps in (("new process reusing the pid", True), ("old round of the exited one", False)):
            with self.subTest(case):
                self.state_path.unlink(missing_ok=True)
                self._v23_seed_exited_incarnation()
                stale_old_round = runtime_state.load_runtime_state(self.config)
                stale_old_round["supervisor"].update({"lifecycle": "running", "last_heartbeat_at": "2026-01-01T00:20:00Z"})
                clock, fake_utc_now, fake_monotonic = self._v23_clock(600)

                def stage_120s(*_args, clock=clock, **_kwargs):
                    clock[0] += 120
                    return False

                logged = []
                with ExitStack() as stack:
                    self._run_once_context(
                        stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=logged,
                        stage_side_effects={"sync_coordination_files": stage_120s, "poll_workers": stage_120s},
                    )
                    # A new process remembers no loop of its own.
                    stack.enter_context(patch.object(sv, "_PROCESS_LOOP_SEQ_BY_PID", {} if bootstraps else {self.pid: 7}))
                    if bootstraps:
                        sv.bootstrap_supervisor_runtime_state(self.config, lifecycle="starting")
                        booted = json.loads(self.state_path.read_text())["supervisor"]
                        self.assertEqual(
                            (booted["lifecycle"], booted["started_at"], booted["last_loop_seq"],
                             booted["last_successful_loop_at"]),
                            ("starting", "2026-01-01T00:10:00Z", 0, None),
                        )
                    sv.run_once(self.config, watch=False, once=True)

                disk = json.loads(self.state_path.read_text())["supervisor"]
                if bootstraps:
                    # Start, the checkpoint after 240s and the end are all published.
                    self.assertEqual(
                        (disk["lifecycle"], disk["started_at"], disk["last_loop_seq"], disk["last_loop_started_at"],
                         disk["last_successful_loop_at"], disk["last_heartbeat_at"]),
                        ("running", "2026-01-01T00:10:00Z", 1, "2026-01-01T00:10:00Z",
                         "2026-01-01T00:14:00Z", "2026-01-01T00:14:00Z"),
                    )
                    self.assertEqual(disk["last_loop_duration_ms"], 240000)
                else:
                    self.assertEqual(
                        (disk["lifecycle"], disk["started_at"], disk["last_loop_seq"], disk["last_heartbeat_at"]),
                        ("stopping", "2025-12-31T23:50:00Z", 7, "2026-01-01T00:01:00Z"),
                    )
                # A snapshot of the exited process saved late changes nothing of what is on disk now.
                before = json.loads(self.state_path.read_text())["supervisor"]
                runtime_state.save_runtime_state(self.config, stale_old_round)
                self.assertEqual(json.loads(self.state_path.read_text())["supervisor"], before)

    def test_reused_pid_takes_over_whatever_the_clock_says(self):
        # The predecessor started at -600 and stopped with a heartbeat of 60, and had this very pid.
        own_start = common.process_started(self.pid)
        for case, boot in (("later", 600), ("second it stopped in", 60), ("second it started in", -600), ("set back", -4200)):
            for recorded in ({"pid": self.pid, "started": own_start - 1}, None):
                with self.subTest(case, recorded=recorded):
                    self.state_path.unlink(missing_ok=True)
                    self._v23_seed_exited_incarnation()
                    disk = json.loads(self.state_path.read_text())
                    disk["supervisor"].update(process=recorded, last_loop_started_at=at(boot))
                    self.state_path.write_text(json.dumps(disk))
                    late = runtime_state.load_runtime_state(self.config)
                    late["supervisor"].update(lifecycle="running", last_heartbeat_at=at(9000))
                    clock, fake_utc_now, fake_monotonic = self._v23_clock(boot)
                    published = []

                    def stage_120s(*_args, clock=clock, published=published, **_kwargs):
                        published.append(json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"])
                        clock[0] += 120
                        return False

                    with ExitStack() as stack:
                        self._run_once_context(
                            stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=[],
                            stage_side_effects={"sync_coordination_files": stage_120s, "poll_workers": stage_120s},
                        )
                        stack.enter_context(patch.object(sv, "_PROCESS_LOOP_SEQ_BY_PID", {}))
                        sv.bootstrap_supervisor_runtime_state(self.config)
                        booted = json.loads(self.state_path.read_text())["supervisor"]
                        # Nothing of the predecessor is left to hide that this one gets no further.
                        self.assertEqual(
                            (booted["lifecycle"], booted["started_at"], booted["last_heartbeat_at"], booted["last_loop_seq"],
                             booted["last_loop_started_at"], booted["last_successful_loop_at"]),
                            ("starting", at(boot), at(boot), 0, None, None),
                        )
                        # What the predecessor still held in memory changes nothing.
                        for save in (runtime_state.save_runtime_state, sv._save_supervisor_heartbeat_state):
                            save(self.config, deepcopy(late))
                            self.assertEqual(json.loads(self.state_path.read_text())["supervisor"], booted)
                        sv.run_once(self.config, watch=False, once=True)
                    done = json.loads(self.state_path.read_text())["supervisor"]
                    self.assertEqual(published, [at(boot), at(boot + 120)])
                    self.assertEqual(
                        (done["lifecycle"], done["last_heartbeat_at"], done["last_successful_loop_at"], done["last_loop_seq"]),
                        ("running", at(boot + 240), at(boot + 240), 1),
                    )
                    runtime_state.save_runtime_state(self.config, late)
                    self.assertEqual(json.loads(self.state_path.read_text())["supervisor"], done)

    def _watchdog_at(self, stack, seconds, *, stale_after, idle, stopped=None):
        """Until ``stack`` ends a watchdog runs at ``seconds``, and what it stops goes to ``stopped``. Returns its settings."""
        self.config["watchdog"] = {
            "state_file": str(self.tmp_dir / "watchdog-state.json"), "metrics_file": str(self.tmp_dir / "metrics.jsonl"),
            "heartbeat_stale_seconds": stale_after, "backoff_schedule_seconds": [0], "max_restarts_per_window": 99,
            "max_restarts_per_hour": 99,
        }
        now = SimpleNamespace(now=lambda _zone: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds))
        settings = supervisor_watchdog.watchdog_settings(self.config)
        resource = {"disk_free_gb": 10.0, "disk_used_percent": 50.0, "memory_available_mb": 4096, "load_1m": 1.0,
                    "active_worker_count": 0, "state_parent_writable": True}

        def stop(*_args):
            if stopped is not None:
                stopped.append(seconds)
            return {}, True

        for target, name, value in (
            (supervisor_watchdog, "datetime", now), (rollout, "datetime", now),
            (supervisor_watchdog, "lock_holder", lambda _config: None),
            (supervisor_watchdog, "supervisor_lock_held", lambda _config: True),
            (supervisor_watchdog, "observe_loop_progress", lambda *_args: idle),
            (supervisor_watchdog, "resource_snapshot", lambda *_args: resource),
            (supervisor_watchdog, "stop_live_supervisor", stop),
            (supervisor_watchdog, "start_supervisor", lambda *_args: (4242, None)),
        ):
            stack.enter_context(patch.object(target, name, value))
        return settings

    def _probe(self, seconds, *, stale_after, idle):
        """What the watchdog and a rollout that waits for this supervisor each decide by the state on disk."""
        before = json.loads(self.state_path.read_text())
        with ExitStack() as stack:
            settings = self._watchdog_at(stack, seconds, stale_after=stale_after, idle=idle)
            stack.enter_context(patch.object(rollout.common, "iter_supervisor_pids", lambda _runtime: [self.pid]))
            serving = rollout.loaded_runtime_failure(
                SimpleNamespace(config=self.config, settings=settings), self.tmp_dir,
                PROVENANCE["code_sha"], PROVENANCE["config_digest"], self.pid,
            )
            decision = supervisor_watchdog.run_watchdog(self.config, restart=True)
        after = json.loads(self.state_path.read_text())
        restarts = decision["decision"] == "restart_supervisor"
        self.assertEqual(bool(after["watchdog"].get("safe_mode_until")), restarts)
        self.assertEqual({**after, "watchdog": None}, {**before, "watchdog": None})
        waits = isinstance(serving, rollout.FirstLoopUnfinished)
        return (decision["heartbeat_age_seconds"], decision["reason"],
                "served" if serving is None else "waits" if waits else serving.partition(": ")[2])

    def test_native_decisions_on_the_recorded_loop(self):
        healthy, busy, stale, too_long = "supervisor_healthy", "supervisor_busy", "stale_heartbeat", "long_loop"
        # The loop starts at 0; stages end at the given seconds, of which the last one ends the loop. A probe is
        # (second, seconds since a command finished) -> (heartbeat age, watchdog, rollout), with the state as it was then.
        advancing = (120, 291, 402, 529, 639, 681)
        cases = (
            ("first loop of 681s", False, 400, advancing, None, {
                (401, 10): (110, healthy, "waits"), (638, 10): (109, healthy, "waits"),
                (681, 10): (0, healthy, "served"),
            }),
            ("later loop of 681s", True, 360, advancing, None, {
                (401, 10): (110, healthy, "served"), (681, 10): (0, healthy, "served"),
            }),
            ("stage that hangs", False, 400, (120, 291, 2000), None, {
                (691, 300): (400, healthy, "waits"), (692, 300): (401, stale, stale), (692, 10): (401, busy, stale),
            }),
            ("first loop that never ends", False, 900, (900, 1700, 2500, 3400, 4000), None, {
                (3399, 10): (899, healthy, "waits"), (3599, 10): (199, healthy, "waits"),
                (3600, 10): (200, too_long, too_long), (3700, 10): (300, too_long, too_long),
            }),
            ("begun in the second the last one ended", True, 900, (900, 1700, 2500, 3400, 4000), None, {
                (3399, 10): (899, healthy, "served"), (3700, 10): (300, too_long, too_long),
            }),
            ("ended in the second it began, recorded at 901", True, 900, (0,), 901, {
                (901, 300): (0, healthy, "served"), (1801, 300): (900, healthy, "served"),
                (1802, 300): (901, stale, stale), (4000, 10): (3099, busy, stale),
            }),
        )
        for case, after_another, stale_after, ends, recorded_at, probes in cases:
            with self.subTest(case):
                for leftover in self.tmp_dir.glob("*state.json*"):
                    leftover.unlink()
                clock, fake_utc_now, fake_monotonic = self._v23_clock(0)
                pending, snapshots = sorted(probes), []
                names = ("sync_coordination_files", "poll_workers", "reconcile_capacity_controller",
                         "dispatch_ready_tasks", "process_queue", "check_branch_drift")

                def stage(end, pending=pending, snapshots=snapshots, clock=clock):
                    def run(*_args, **_kwargs):
                        # The disk as the probes see it that come before this stage is done.
                        while pending and pending[0][0] < end:
                            snapshots.append((pending.pop(0), self.state_path.read_bytes()))
                        clock[0] = end
                        return False
                    return run

                real_lock = runtime_state.runtime_state_transaction_lock
                over = []

                @contextmanager
                def slow_lock(path, clock=clock, over=over, recorded_at=recorded_at, real_lock=real_lock):
                    with real_lock(path):
                        if over and recorded_at:
                            clock[0] = recorded_at
                        yield

                stages = dict(zip(names, map(stage, ends), strict=False))
                last = stages.pop(names[len(ends) - 1])

                def last_stage(*args, last=last, over=over, **kwargs):
                    over.append(True)
                    return last(*args, **kwargs)

                with ExitStack() as stack:
                    self._run_once_context(
                        stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=[],
                    )
                    stack.enter_context(patch.object(sv, "loaded_runtime_provenance", return_value=PROVENANCE))
                    stack.enter_context(patch.object(sv, "_PROCESS_LOOP_SEQ_BY_PID", {}))
                    sv.bootstrap_supervisor_runtime_state(self.config)
                    if after_another:
                        sv.run_once(self.config, watch=False, once=True)
                    for name, effect in {**stages, names[len(ends) - 1]: last_stage}.items():
                        stack.enter_context(patch.object(sv, name, side_effect=effect))
                    stack.enter_context(patch.object(runtime_state, "runtime_state_transaction_lock", slow_lock))
                    sv.run_once(self.config, watch=False, once=True)
                snapshots += [(probe, self.state_path.read_bytes()) for probe in pending]
                for (second, idle), disk in snapshots:
                    with self.subTest(case, second=second, idle=idle):
                        self.state_path.write_bytes(disk)
                        age, watchdog, serving = self._probe(second, stale_after=stale_after, idle=idle)
                        self.assertEqual((age, watchdog, serving), probes[(second, idle)])

    @contextmanager
    def _failing_disk(self, step, error, *, also=None):
        """The disk fails ``runtime_state`` with ``error`` at ``step`` of its atomic write, and with ``also`` at the cleanup."""
        make = tempfile.NamedTemporaryFile

        def fail(*_args, **_kwargs):
            raise error

        def fail_cleanup(*_args, **_kwargs):
            raise also

        def half_written(*args, **kwargs):
            handle = make(*args, **kwargs)
            write = handle.write

            def write_half(text):
                write(text[: len(text) // 2])
                handle.flush()
                raise error

            handle.write = write_half
            return handle

        with ExitStack() as stack:
            if step == "write":
                stack.enter_context(patch.object(runtime_state.tempfile, "NamedTemporaryFile", half_written))
            else:
                stack.enter_context(patch.object(runtime_state.os, step, fail))
            if also is not None:
                stack.enter_context(patch.object(runtime_state.os, "unlink", fail_cleanup))
            yield

    def _run_stages(self, stages, *, probes=(), watch=False, planning=False, launches=None, wakes=None, module=sv,
                    fail_at=(), fail_step="replace", booting=False, logged_lines=None, dead=None, each=lambda: None):
        """Run bootstrap and one loop whose ``stages`` (name, second it ends at) take all the time.

        ``launches`` (second it ends at, whether a worker starts) are events for the real queue.
        ``wakes`` (second it ends at, "queued" or why not) are cards for the real ready dispatcher. The
        optional heartbeat writes fail at the seconds in ``fail_at``, at ``fail_step`` of the atomic write.
        ``module`` runs the loop, which is the first one of its process if it is ``booting``: then it settles the
        workers in ``dead`` (record, second it is looked at until). ``each`` is called as a stage begins.
        Returns the age of the heartbeat on disk as each stage begins, the state on disk
        at each second of ``probes``, and the state the loop leaves.
        """
        for leftover in self.tmp_dir.glob("*state.json*"):
            leftover.unlink()
        clock, fake_utc_now, fake_monotonic = self._v23_clock(0)
        pending, snapshots, ages = sorted(probes), {}, {}

        def pass_time(name, end):
            each()
            on_disk = json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"]
            ages[name] = sv.heartbeat_lag_seconds(on_disk, fake_utc_now())
            # The disk as the probes see it that come before this stage is done.
            while pending and pending[0] < end:
                snapshots[pending.pop(0)] = self.state_path.read_bytes()
            clock[0] = end

        def stage(name, end):
            def run(*_args, **_kwargs):
                pass_time(name, end)
                return False
            return run

        def write_heartbeat(path, payload):
            with self._failing_disk(fail_step, OSError(28, "No space left on device")) if clock[0] in fail_at else nullcontext():
                runtime_state.write_runtime_state(path, payload)

        def deliver(request):
            number = int(request.task_id.rpartition("-")[2])
            end, starts = launches[number]
            pass_time(request.task_id, end)
            return DeliveryResult(
                ok=starts, adapter="codex", mode="codex", target="codex", auto_delivered=starts,
                manual_confirmation_required=False, run_id=f"run-{number}", error=None if starts else "refused",
            )

        def check_card(_state, task, *_args, **_kwargs):
            # The last check before a card is chosen, and again before it is queued: by then its branch and
            # its PR have been asked for, which is what takes the time.
            end, outcome = wakes[int(task["id"].rpartition("-")[2])]
            if task["id"] not in ages:
                pass_time(task["id"], end)
            return outcome == "refused"

        enqueue = watch_events.enqueue_event

        def append_wake(config, event):
            if wakes[int(event["task_id"].rpartition("-")[2])][1] == "queue not writable":
                raise OSError(28, "No space left on device")
            return enqueue(config, event)

        def look_at(task_id):
            # A worker takes its time once, before anything is done about it.
            if task_id not in ages:
                pass_time(task_id, next(end for worker, end in dead if worker["task_id"] == task_id))

        back_up, read_log = sv._quarantine_and_preserve_dirty_worktree, module.update_from_log

        def look_at_worktree(config, state, worktree, task_id, **kwargs):
            look_at(task_id)
            return back_up(config, state, worktree, task_id, **kwargs)

        def look_at_log(config, worker):
            look_at(worker["task_id"])
            read_log(config, worker)

        effects = {"process_queue": module.process_queue} if launches else {}
        if wakes:
            effects["dispatch_ready_tasks"] = module.dispatch_ready_tasks
            self.config["ready_dispatcher"] = {"max_dispatches_per_tick": len(wakes)}
            self.config["agents"] = {
                f"codex{number}": {"display_name": f"Codex{number}", "provider": f"codex{number}", "adapter": "codex"}
                for number in range(len(wakes) + 1)
            }
            self.status_path.write_text(json.dumps({"tasks": [
                {"id": f"WAKE-{number}", "status": "todo", "priority": "P1", "owner": f"Codex{number}",
                 "reviewer": f"Codex{len(wakes)}", "depends_on": []}
                for number in range(len(wakes))
            ]}))
        self.queue_path.write_text("".join(
            json.dumps({"event_id": f"evt-{number}", "task_id": f"TASK-{number}", "target_agent": "codex",
                        "provider": "codex", "reason": "owned_ready_dispatch", "message": "work"}) + "\n"
            for number in range(len(launches or ()))
        ) + "".join(
            json.dumps({"event_id": worker["queue_event_id"], "task_id": worker["task_id"], "target_agent": "codex",
                        "provider": "codex", "reason": "owned_ready_dispatch", "message": "work"}) + "\n"
            for worker, _end in dead or ()
        ))
        with ExitStack() as stack:
            self._run_once_context(
                stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic,
                logged_lines=[] if logged_lines is None else logged_lines, watch=watch, module=module,
                stage_side_effects=effects,
            )
            stack.enter_context(patch.object(module, "_BOOT_RECONCILED", not booting))
            stack.enter_context(patch.object(module, "loaded_runtime_provenance", return_value=PROVENANCE))
            stack.enter_context(patch.object(module, "_PROCESS_LOOP_SEQ_BY_PID", {}))
            stack.enter_context(patch.object(module, "discussion_planning_is_active", return_value=planning))
            stack.enter_context(patch.object(module, "write_runtime_state", write_heartbeat))
            # The queue calls the module imported as ``supervisor``, whichever one runs the loop.
            for name, value in (
                ("utc_now", fake_utc_now), ("prepare_worker_workspace", lambda *_args, **_kwargs: (True, None)),
                ("stale_dispatch_skip_message", lambda *_args: None),
                ("agent_auto_dispatch_block_reason", lambda *_args: None),
                ("launch_protection_refusal", lambda *_args: None),
                ("select_dispatch_agent_id", lambda _config, _state, agent_id, *_args: agent_id),
                ("build_adapter", lambda *_args, **_kwargs: SimpleNamespace(deliver=deliver)),
                ("sync_dispatched_task_status", lambda *_args: True),
            ) if launches else ():
                stack.enter_context(patch.object(sv, name, value))
            if wakes:
                stack.enter_context(patch("dispatch_engine.worktree_block_still_matches_dispatch", check_card))
                stack.enter_context(patch.object(sv.runtime_ai_status, "resolve_task_sha", lambda *_args, **_kwargs: None))
                stack.enter_context(patch.object(watch_events, "enqueue_event", append_wake))
            module.bootstrap_supervisor_runtime_state(self.config)
            if dead:
                stack.enter_context(patch.object(sv, "_quarantine_and_preserve_dirty_worktree", look_at_worktree))
                stack.enter_context(patch.object(module, "update_from_log", look_at_log))
                state = json.loads(self.state_path.read_text())
                for worker, _end in dead:
                    state["workers"][worker["run_id"]] = deepcopy(worker)
                    state["queue"]["events"][worker["queue_event_id"]] = {"status": "started"}
                self.state_path.write_text(json.dumps(state))
            for name, end in stages:
                target = module.release_lease_integration if name == "process_release_lease_issuance" else module
                stack.enter_context(patch.object(target, name, side_effect=stage(name, end)))
            module.run_once(self.config, watch=watch, once=True)
        self.assertIsNone(runtime_state.LOOP_PROGRESS.get())
        final = self.state_path.read_bytes()
        snapshots.update(dict.fromkeys(pending, final))
        return ages, snapshots, json.loads(final)

    def _supervisor_as_main(self):
        """In production the loop runs in ``__main__``, and the stages call the copy imported as ``supervisor``."""
        spec = importlib.util.spec_from_file_location("supervisor_as_main", sv.__file__)
        as_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(as_main)
        return as_main

    def test_the_ready_dispatcher_publishes_each_wake_it_has_queued(self):
        healthy, stale, too_long = "supervisor_healthy", "stale_heartbeat", "long_loop"
        before, after = (("sync_coordination_files", 250), ("poll_workers", 291)), (("sync_github_bus", 681),)
        ends = (378, 465, 552)
        none_queued = {378: (128, healthy, "waits"), 610: (360, healthy, "waits"), 611: (361, stale, stale)}
        cases = (
            # The last card is looked at until 639 and refused; that the whole stage is done is published then.
            ("three cards queued", (*before, *after), [*((end, "queued") for end in ends), (639, "refused")], {
                250: (0, healthy, "waits"), 291: (41, healthy, "waits"), 377: (127, healthy, "waits"),
                378: (0, healthy, "waits"), 465: (0, healthy, "waits"), 552: (0, healthy, "waits"),
                611: (59, healthy, "waits"), 638: (86, healthy, "waits"), 639: (0, healthy, "waits"),
                681: (0, healthy, "served"),
            }),
            ("the second hangs", before, [(378, "queued"), (2000, "queued")], {
                611: (233, healthy, "waits"), 738: (360, healthy, "waits"), 739: (361, stale, stale),
            }),
            ("one queued, the rest refused", before, [(378, "queued"), *((end, "refused") for end in (552, 720, 900))], {
                738: (360, healthy, "waits"), 739: (361, stale, stale),
            }),
            ("all refused", (*before, *after), [(end, "refused") for end in (*ends, 639)], none_queued),
            ("queue not writable", (*before, *after), [(end, "queue not writable") for end in (*ends, 639)], none_queued),
            ("they are queued for over an hour", before, [(end, "queued") for end in range(550, 4000, 300)], {
                3599: (49, healthy, "waits"), 3600: (50, too_long, too_long),
            }),
        )
        for module in (sv, self._supervisor_as_main()):
            for case, stages, wakes, probes in cases:
                with self.subTest(case, module=module.__name__):
                    ages, snapshots, final = self._run_stages(stages, probes=probes, wakes=wakes, module=module)
                    # Every card came up, one after the other, and only what was queued is in the queue.
                    self.assertEqual([name for name in ages if name.startswith("WAKE-")],
                                     [f"WAKE-{number}" for number in range(len(wakes))])
                    self.assertEqual(
                        [event["task_id"] for event in runtime_state.load_event_queue(self.config)],
                        [f"WAKE-{number}" for number, (_end, outcome) in enumerate(wakes) if outcome == "queued"],
                    )
                    self.assertEqual(final["supervisor"]["last_loop_duration_ms"], max(stages[-1][1], wakes[-1][0]) * 1000)
                    for second, expected in probes.items():
                        with self.subTest(second=second):
                            self.state_path.write_bytes(snapshots[second])
                            self.assertEqual(self._probe(second, stale_after=360, idle=300), expected)

    def test_a_queue_publishes_each_worker_it_has_started(self):
        healthy, stale, too_long = "supervisor_healthy", "stale_heartbeat", "long_loop"
        before, after = (("sync_coordination_files", 250), ("poll_workers", 291)), (("sync_github_bus", 681),)
        started = [(378, True), (465, True), (552, True), (639, True)]
        cases = (
            ("four workers start", (*before, *after), started, {
                250: (0, healthy, "waits"), 291: (41, healthy, "waits"), 377: (127, healthy, "waits"),
                378: (0, healthy, "waits"), 465: (0, healthy, "waits"), 552: (0, healthy, "waits"),
                611: (59, healthy, "waits"), 639: (0, healthy, "waits"), 681: (0, healthy, "served"),
            }),
            ("the second hangs", before, [(378, True), (2000, True)], {
                611: (233, healthy, "waits"), 738: (360, healthy, "waits"), 739: (361, stale, stale),
            }),
            ("none starts", (*before, *after), [(end, False) for end, _starts in started], {
                378: (128, healthy, "waits"), 610: (360, healthy, "waits"), 611: (361, stale, stale),
            }),
            ("they start for over an hour", before, [(end, True) for end in range(550, 4000, 300)], {
                3599: (49, healthy, "waits"), 3600: (50, too_long, too_long),
            }),
        )
        for module in (sv, self._supervisor_as_main()):
            for case, stages, launches, probes in cases:
                with self.subTest(case, module=module.__name__):
                    _ages, snapshots, final = self._run_stages(stages, probes=probes, launches=launches, module=module)
                    runs = {f"run-{number}" for number, (_end, starts) in enumerate(launches) if starts}
                    self.assertEqual(set(final["workers"]), runs)
                    self.assertEqual(
                        [final["queue"]["events"][f"evt-{number}"]["status"] for number in range(len(launches))],
                        ["started" if starts else "failed" for _end, starts in launches],
                    )
                    self.assertEqual(final["supervisor"]["last_loop_duration_ms"], max(stages[-1][1], launches[-1][0]) * 1000)
                    for second, expected in probes.items():
                        with self.subTest(second=second):
                            self.state_path.write_bytes(snapshots[second])
                            self.assertEqual(self._probe(second, stale_after=360, idle=300), expected)

    def test_a_worker_started_outside_a_loop_publishes_nothing(self):
        self._seed_running_state()
        state = runtime_state.load_runtime_state(self.config)
        result = DeliveryResult(ok=True, adapter="codex", mode="codex", target="codex", auto_delivered=True,
                                manual_confirmation_required=False, run_id="run-0")
        with (
            patch.object(sv, "utc_now", lambda: at(200)),
            patch.object(sv, "build_adapter", lambda *_args, **_kwargs: SimpleNamespace(deliver=lambda _request: result)),
        ):
            self.assertTrue(sv.start_worker_for_request(
                self.config, state, {}, sv.build_request(self.config, {"target_agent": "codex", "task_id": "TASK-0", "message": "work"}),
                queue_event_id=None, attempt_count=1, event_id_for_log=None,
            )[0])
        disk = json.loads(self.state_path.read_text())
        self.assertIn("run-0", disk["workers"])
        self.assertEqual(disk["supervisor"]["last_heartbeat_at"], self.h0)

    def test_a_checkpoint_that_cannot_be_written_does_not_stop_the_loop(self):
        queue = [(490, True), (560, True), (630, True)]
        stages = (
            ("load_provider_report", 70), ("sync_coordination_files", 140), ("poll_workers", 210),
            ("reconcile_capacity_controller", 280), ("process_release_lease_issuance", 350), ("dispatch_ready_tasks", 420),
            ("sync_github_bus", 700), ("check_branch_drift", 770), ("prune_orphan_worktrees", 840),
            ("maintain_worker_scratch", 910), ("maybe_auto_commit_archive", 980),
        )
        order = {end: name for name, end in stages} | {end: f"TASK-{number}" for number, (end, _starts) in enumerate(queue)}
        ends = sorted(order)
        for step, fail_at in product(
            ("write", "fsync", "replace"), (*((end,) for end in ends), tuple(ends[3:6]), tuple(ends))
        ):
            with self.subTest(step, fail_at=fail_at):
                logged = []
                ages, _snapshots, final = self._run_stages(
                    stages, launches=queue, fail_at=fail_at, fail_step=step, logged_lines=logged,
                )
                self.assertEqual([path.name for path in self.tmp_dir.iterdir() if path.name.startswith("tmp")], [])
                expected, published = {}, 0
                for begins, ends_at in zip([0, *ends], ends, strict=False):
                    published = published if begins in fail_at else begins
                    expected[order[ends_at]] = begins - published
                # Every stage ran, every worker started; only what reached the disk counts as published.
                self.assertEqual(ages, expected)
                self.assertEqual(set(final["workers"]), {"run-0", "run-1", "run-2"})
                sup = final["supervisor"]
                self.assertEqual((sup["lifecycle"], sup["last_successful_loop_at"], sup["last_heartbeat_at"]),
                                 ("running", at(980), at(980)))
                failures = sum("checkpoint not published: OSError" in line for line in logged)
                self.assertGreaterEqual(failures, len(fail_at), logged)
                silent = max(expected.values()) + 70
                warned = [line for line in logged if "heartbeat lag exceeded threshold" in line]
                self.assertEqual(len(warned), int(silent > 240), logged)
                if warned:
                    self.assertIn(f"{silent:.1f}s > 240.0s", warned[0])

    def test_a_failed_atomic_write_leaves_the_file_as_it_was_and_nothing_beside_it(self):
        kept, added = ({"event_id": f"evt-{name}", "message": "工作"} for name in ("kept", "added"))
        self._seed_running_state()
        self.queue_path.write_text(json.dumps(kept) + "\n")

        def save_state():
            state = runtime_state.load_runtime_state(self.config)
            state["supervisor"]["mode_status"] = "必要"
            runtime_state.save_runtime_state(self.config, state)

        def replace_queue():
            runtime_state.replace_event_queue(self.config, original_events=[kept], retained_events=[kept, added])

        for name, path, write in (("state", self.state_path, save_state), ("queue", self.queue_path, replace_queue)):
            before = path.read_bytes()
            for step, times in product(("write", "fsync", "replace"), (1, 3)):
                with self.subTest(name, step=step, times=times):
                    for _attempt in range(times):
                        error = OSError(28, "No space left on device")
                        with self._failing_disk(step, error), self.assertRaises(OSError) as raised:
                            write()
                        self.assertIs(raised.exception, error)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual([left.name for left in self.tmp_dir.iterdir() if left.name.startswith("tmp")], [])
                with self.subTest(name, step=step, cleanup="fails too"):
                    error = OSError(28, "No space left on device")
                    with (
                        self._failing_disk(step, error, also=OSError(5, "Input/output error")),
                        self.assertRaises(OSError) as raised,
                    ):
                        write()
                    self.assertIs(raised.exception, error)
                    self.assertEqual(path.read_bytes(), before)
                    for left in self.tmp_dir.glob("tmp*"):
                        left.unlink()
            write()
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["supervisor"]["mode_status"], "必要")
        self.assertEqual(self.state_path.read_text(), json.dumps(state, indent=2, ensure_ascii=False) + "\n")
        self.assertEqual(self.queue_path.read_text(), "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (kept, added)))

    def test_an_item_of_a_loop_over_many_is_reported_once_it_is_on_disk(self):
        """Each stage that saves its items one by one in this file; what is refused or fails to be saved is not reported."""
        card = {"id": "TASK-1", "status": "todo", "owner": "Codex", "reviewer": "Claude", "waiting_for": "Gone"}
        status = {"tasks": [card]}
        planning = {"session_id": "s", "status": "active", "readouts": {"Codex": {}, "Claude": {}}, "baton_owner": "Codex"}
        self.config["agents"] = {name: {"display_name": name.title(), "provider": name} for name in ("codex", "claude")}
        dead = {
            f"run-{number}": {"run_id": f"run-{number}", "task_id": f"TASK-{number}", "status": "running", "pid": 0}
            for number in range(3)
        }

        def boot():
            sv.reconcile_runtime_on_boot(self.config, {"workers": deepcopy(dead), "queue": {"events": {}}})

        def saved(result):
            return lambda *_args, **_kwargs: result

        reassign = {
            "task_assignment_integrity_issues": saved(["reviewer_unavailable:x"]),
            "get_agent_reassignment_candidates": saved(["Pi"]), "first_viable_agent": saved("Pi"),
            "review_is_independent": saved(True), "task_review_source_identity": saved(
                SimpleNamespace(pools=(), agents=(), error=None, pins_owner=lambda _owner: False)),
        }
        cases = (
            ("planning wakes", lambda: sv.dispatch_discussion_planning(self.config, {}, planning, {}),
             {}, (patch.object(sv, "enqueue_event", side_effect=OSError(28, "full")),), 2),
            ("a card returned to its owner", lambda: sv.requeue_task_for_ci_repair(
                self.config, status, card, message="m", clear_approval=True),
             {"status_transition.requeue_task_for_ci_repair": saved(True)},
             (patch("status_transition.requeue_task_for_ci_repair", saved(False)),), 1),
            ("a card given to another reviewer", lambda: sv.normalize_task_assignment_integrity(
                self.config, {}, deepcopy(status), deepcopy(card)),
             {**{f"supervisor.{name}": value for name, value in reassign.items()},
              "supervisor.persist_task_reassignment": saved(True)},
             (patch.object(sv, "persist_task_reassignment", saved(False)),), 1),
            ("a card taken from a lane that may not have it", lambda: sv.normalize_mainline_task_assignment(
                self.config, card, status_snapshot=status),
             {**{f"supervisor.{name}": value for name, value in reassign.items()},
              "supervisor.blocked_task_auto_recovery_eligible": saved(False),
              "supervisor.task_has_unresolved_decision_obligation": saved(False),
              "supervisor.agent_can_take_task": lambda _config, name, *_args, **_kwargs: name != "Codex",
              "supervisor.persist_task_reassignment": saved(True)},
             (patch.object(sv, "persist_task_reassignment", saved(False)),), 1),
            ("work kept of dead workers", boot, {"supervisor._back_up_dead_worker_worktree": saved(True)},
             (patch.object(sv, "_back_up_dead_worker_worktree", saved(False)),), 3),
        )
        for case, run, stands_in, not_saved, items in cases:
            for fails in (False, True):
                with self.subTest(case, fails=fails), ExitStack() as stack:
                    reported = []
                    self.queue_path.write_text("")
                    stack.callback(runtime_state.LOOP_PROGRESS.reset,
                                   runtime_state.LOOP_PROGRESS.set(lambda reported=reported: reported.append(1)))
                    for name, value in stands_in.items():
                        stack.enter_context(patch(name, value))
                    for patched in not_saved if fails else ():
                        stack.enter_context(patched)
                    if fails and case == "planning wakes":
                        with self.assertRaises(OSError):
                            run()
                    else:
                        run()
                    self.assertEqual(len(reported), 0 if fails else items)

    def test_a_watchdog_that_waits_for_the_lock_judges_what_the_loop_has_just_written(self):
        # The loop holds the lock to write (heartbeat, second) when the watchdog probes. All that it can read is older.
        got_on = "supervisor_got_on:"
        cases = (
            ("the loop is finished", (("poll_workers", 3550), ("sync_github_bus", 3600)), 3600, 900, got_on + "long_loop"),
            ("the next stage is finished", (("poll_workers", 3000), ("sync_github_bus", 3400), ("check_branch_drift", 3410)),
             3400, 360, got_on + "stale_heartbeat"),
            ("a stage is finished past the limit of the loop", (("poll_workers", 3700), ("sync_github_bus", 3710)),
             3700, 360, None),
        )
        write = runtime_state.write_runtime_state
        for case, stages, second, stale_after, kept_for in cases:
            with self.subTest(case), ExitStack() as stack:
                decisions, stopped, watchdogs = [], [], []
                (self.tmp_dir / "watchdog-state.json").unlink(missing_ok=True)

                def probe(decisions=decisions):
                    decisions.append(supervisor_watchdog.run_watchdog(self.config, restart=True))

                def write_while_awaited(path, payload, second=second, watchdogs=watchdogs, probe=probe):
                    if not watchdogs and payload["supervisor"]["last_heartbeat_at"] == at(second):
                        watchdogs.append(threading.Thread(target=probe))
                        watchdogs[0].start()
                        wait_until_awaited(self.state_path)
                    write(path, payload)

                def decided(watchdogs=watchdogs):
                    for watchdog in watchdogs:
                        watchdog.join(30)

                self._watchdog_at(stack, second, stale_after=stale_after, idle=300, stopped=stopped)
                stack.enter_context(patch.object(runtime_state, "write_runtime_state", write_while_awaited))
                _ages, _snapshots, final = self._run_stages(stages, each=decided)
                decided()
                attempts = json.loads((self.tmp_dir / "watchdog-state.json").read_text())["restart_attempts"]
                self.assertEqual(final["supervisor"]["last_successful_loop_at"], at(stages[-1][1]))
                final = json.loads(self.state_path.read_text())
                if kept_for is None:
                    self.assertEqual((decisions[0]["decision"], decisions[0]["reason"]), ("restart_supervisor", "stale_heartbeat"))
                    self.assertTrue(final["watchdog"]["safe_mode_until"])
                    self.assertEqual((stopped, len(attempts)), ([second], 1))
                    continue
                self.assertEqual((decisions[0]["decision"], decisions[0]["reason"]), ("observe_only", kept_for))
                self.assertFalse(final["watchdog"].get("safe_mode_until"))
                self.assertEqual((stopped, attempts), ([], []))

    def _dead_workers(self):
        """Four workers that are gone, each with a worktree of its own in a real repository."""
        repo = self.tmp_dir / "repo"

        def git(*args, cwd=repo):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           cwd=cwd, check=True, capture_output=True)

        repo.mkdir()
        git("init", "-b", "dev")
        (repo / "README.md").write_text("base\n")
        git("add", "README.md")
        git("commit", "-m", "base")
        self.config.update(
            coordination={"repositories": {"pantheon": {"repo": None, "local_path": str(repo), "default_branch": "dev"}}},
            branch_workflow={"task_branch_prefix": "task/", "dev_branch": "dev"},
            providers={"codex": {"delivery_mode": "codex"}, "claude": {"delivery_mode": "claude_cli"}},
            agents={name: {"display_name": name.title(), "provider": name, "adapter": adapter, "account_pool": f"{name}_main"}
                    for name, adapter in (("codex", "codex"), ("claude", "claude_cli"))},
        )
        self.status_path.write_text(json.dumps({"tasks": [
            {"id": f"TASK-{number}", "status": "todo", "owner": "Codex", "reviewer": "Claude", "repository": "pantheon"}
            for number in range(4)
        ]}))
        workers = []
        for number in range(4):
            worktree = self.tmp_dir / "worktrees" / f"task-{number}"
            git("worktree", "add", "-b", f"task/TASK-{number}", str(worktree))
            workers.append({"run_id": f"run-{number}", "task_id": f"TASK-{number}", "status": "running", "pid": 0,
                            "provider": "codex", "agent_id": "codex", "queue_event_id": f"evt-{number}",
                            "workspace_path": str(worktree), "workspace_branch": f"task/TASK-{number}"})
        return workers

    def test_boot_publishes_each_worker_it_has_saved_something_of(self):
        """Settling dead workers takes until 120, 240, 350 and 2000; what counts is what is on disk of each."""
        healthy, stale = "supervisor_healthy", "stale_heartbeat"
        gets_on = {
            119: (119, healthy, "waits"), 120: (0, healthy, "waits"), 240: (0, healthy, "waits"),
            350: (0, healthy, "waits"), 361: (11, healthy, "waits"), 710: (360, healthy, "waits"), 711: (361, stale, stale),
        }
        second_hangs = {240: (120, healthy, "waits"), 480: (360, healthy, "waits"), 481: (361, stale, stale)}
        nothing = {120: (120, healthy, "waits"), 350: (350, healthy, "waits"), 360: (360, healthy, "waits"),
                   361: (361, stale, stale)}
        ends, hangs = (120, 240, 350, 2000), (120, 2000, 2010, 2020)
        records = self._dead_workers()
        backups = self.tmp_dir / ".orchestrator" / "worktree-dirt-backups"
        evidence = self.tmp_dir / "evidence"
        fence = {"pending_fence": {"pool_id": "codex_main", "reason": "quota"}}
        add_approval = sv.ensure_worker_deferred_approval

        def deferral(number):
            return {"id": f"tool-{number}", "name": "Bash", "input": {"command": f"make step-{number}"}}

        def approval_of(number):
            use = deferral(number)
            return {"provider": "claude", "worker_run_id": f"run-{number}", "tool_use_id": use["id"],
                    "tool_name": use["name"], "tool_input": use["input"]}

        def queued_before():
            for number in range(4):
                approval_queue.create_approval(self.config, approval_of(number))

        def hook_is_first(config, item):
            approval_queue.create_approval(config, approval_of(int(item["worker_run_id"][-1])))
            return add_approval(config, item)

        def not_saved(*_args, **_kwargs):
            raise OSError(28, "No space left on device")

        # (what each worker left, what is set up, ends, probes, how many are saved by the loop)
        cases = (
            ("fenced, all with work", "work", fence, None, (), ends, gets_on, 4),
            ("fenced, the second hangs", "work", fence, None, (), hangs, second_hangs, 4),
            ("fenced, nothing to back up", "", fence, None, (), ends, nothing, 0),
            ("fenced, no backup can be written", "work", fence, lambda: backups.write_text(""), (), ends, nothing, 0),
            ("dead, all with work", "work", {}, None, (), ends, gets_on, 4),
            ("dead, nothing to back up", "", {}, None, (), ends, nothing, 0),
            ("dead, how it failed is recorded", "log", {}, None, (), ends, gets_on, 4),
            ("the first ran out of quota, which fences the others", "quota", {}, None, (), ends, gets_on, 4),
            ("deferred tools, new", "deferral", {}, None, (), ends, gets_on, 4),
            ("deferred tools, the second hangs", "deferral", {}, None, (), hangs, second_hangs, 4),
            ("deferred tools, all in the queue", "deferral", {}, queued_before, (), ends, nothing, 4),
            ("deferred tools, the hook is first", "deferral", {}, None,
             (patch.object(sv, "ensure_worker_deferred_approval", hook_is_first),), ends, nothing, 4),
            ("deferred tools, no approval can be saved", "deferral", {}, None,
             (patch.object(approval_queue, "save_approval_state", not_saved),), ends, nothing, 0),
        )
        # What the loop finds out by itself does not depend on the copy of the module that runs it; what it reports may.
        for module, tried in ((sv, cases), (self._supervisor_as_main(), [case for case in cases if case[6] is gets_on])):
            for case, left, fields, prepare, patches, until, probes, saved in tried:
                with self.subTest(case, module=module.__name__), ExitStack() as stack:
                    subprocess.run(["rm", "-rf", str(backups), str(evidence)], check=True)
                    backups.parent.mkdir(exist_ok=True)
                    self.approval_path.write_text(json.dumps({"pending": [], "history": []}))
                    dead = []
                    for number, record in enumerate(records):
                        worker = {**record, **deepcopy(fields)}
                        draft, log = Path(worker["workspace_path"]) / "draft.py", self.tmp_dir / f"run-{number}.log"
                        draft.unlink(missing_ok=True)
                        if left in ("work", "quota"):
                            draft.write_text(f"unfinished = {number}\n")
                        if left == "log" or (left == "quota" and number == 0):
                            log.write_text("ERROR: You've hit your usage limit.\n" if left == "quota"
                                           else "ERROR: stream disconnected before completion\n")
                            worker["log_path"] = str(log)
                        elif left == "deferral":
                            log.write_text(json.dumps({"type": "result", "stop_reason": "tool_deferred",
                                                       "session_id": "s", "deferred_tool_use": deferral(number)}) + "\n")
                            worker.update(log_path=str(log), provider="claude", agent_id="claude")
                        dead.append((worker, until[number]))
                    if prepare is not None:
                        prepare()
                    for patched in patches:
                        stack.enter_context(patched)
                    ages, snapshots, final = self._run_stages(
                        (("sync_github_bus", 2030),), probes=probes, module=module, booting=True, dead=dead)
                    self.assertEqual([name for name in ages if name.startswith("TASK-")], [f"TASK-{n}" for n in range(4)])
                    on_disk = (
                        json.loads(self.approval_path.read_text())["pending"] if left == "deferral"
                        else list(evidence.glob("*.json")) if left == "log"
                        else list(backups.glob("*/backup_checksums.sha256"))
                    )
                    self.assertEqual(len(on_disk), saved)
                    self.assertEqual(final["supervisor"]["last_successful_loop_at"], at(2030))
                    for second, expected in probes.items():
                        with self.subTest(second=second):
                            self.state_path.write_bytes(snapshots[second])
                            self.assertEqual(self._probe(second, stale_after=360, idle=300), expected)

    def test_other_failures_still_end_the_loop(self):
        def fail(*_args, **_kwargs):
            raise OSError(5, "stage failed")

        write = runtime_state.write_runtime_state

        def lose_worker(path, payload):
            if payload.get("workers") and payload["supervisor"]["lifecycle"] == "running":
                raise OSError(28, "worker not saved")
            write(path, payload)

        for case, patched, error in (
            ("a stage", patch.object(sv, "auto_materialize_discussion_planning", fail), "stage failed"),
            ("the save of a started worker", patch.object(runtime_state, "write_runtime_state", lose_worker), "worker not saved"),
        ):
            with self.subTest(case):
                real = sv.bootstrap_supervisor_runtime_state

                def bootstrap(config, real=real, patched=patched):
                    real(config)
                    patched.start()
                    self.addCleanup(patched.stop)

                with patch.object(sv, "bootstrap_supervisor_runtime_state", bootstrap):
                    with self.assertRaisesRegex(OSError, error):
                        self._run_stages((("sync_coordination_files", 250),), launches=[(378, True)])
                patched.stop()
                sup = json.loads(self.state_path.read_text())["supervisor"]
                self.assertEqual((sup["lifecycle"], sup["last_successful_loop_at"]), ("degraded", None))

    def test_late_stages_publish_what_they_have_finished(self):
        healthy, stale = "supervisor_healthy", "stale_heartbeat"
        early = (("poll_workers", 291), ("process_queue", 300), ("sync_github_bus", 350))
        # A heartbeat may be 360s old. (second) -> (heartbeat age, watchdog, rollout), with the state as it was then.
        cases = (
            ("gets on", (*early, ("check_branch_drift", 405), ("prune_orphan_worktrees", 550),
                         ("maybe_auto_commit_archive", 681)), {
                291: (0, healthy, "waits"), 300: (9, healthy, "waits"), 350: (59, healthy, "waits"),
                404: (113, healthy, "waits"), 405: (0, healthy, "waits"), 549: (144, healthy, "waits"),
                550: (0, healthy, "waits"), 652: (102, healthy, "waits"), 680: (130, healthy, "waits"),
                681: (0, healthy, "served"),
            }),
            ("scratch cleanup gets on", (*early, ("check_branch_drift", 405), ("prune_orphan_worktrees", 460),
                                         ("maintain_worker_scratch", 550), ("maybe_auto_commit_archive", 681)), {
                549: (144, healthy, "waits"), 652: (102, healthy, "waits"),
            }),
            ("branch drift hangs", (*early, ("check_branch_drift", 2000)), {
                651: (360, healthy, "waits"), 652: (361, stale, stale), 681: (390, stale, stale),
            }),
            ("worktree cleanup hangs", (*early, ("check_branch_drift", 405), ("prune_orphan_worktrees", 2000)), {
                550: (145, healthy, "waits"), 765: (360, healthy, "waits"), 766: (361, stale, stale),
            }),
            ("archive hangs", (*early, ("check_branch_drift", 405), ("prune_orphan_worktrees", 550),
                               ("maybe_auto_commit_archive", 2000)), {
                652: (102, healthy, "waits"), 910: (360, healthy, "waits"), 911: (361, stale, stale),
            }),
        )
        for case, stages, probes in cases:
            _ages, snapshots, final = self._run_stages(stages, probes=probes)
            sup = final["supervisor"]
            with self.subTest(case):
                # What is published on the way changes nothing of what the loop is recorded to have taken.
                self.assertEqual(sup["last_loop_duration_ms"], stages[-1][1] * 1000)
                timings = sup["last_stage_timings_ms"]
                self.assertEqual(sum(timings.values()), stages[-1][1] * 1000)
                self.assertEqual(sup["last_successful_loop_at"], at(stages[-1][1]))
            for second, expected in probes.items():
                with self.subTest(case, second=second):
                    self.state_path.write_bytes(snapshots[second])
                    self.assertEqual(self._probe(second, stale_after=360, idle=300), expected)

    def test_every_stage_that_may_take_long_is_followed_by_a_checkpoint(self):
        late = ("process_queue", "sync_github_bus", "check_branch_drift", "prune_orphan_worktrees",
                "maintain_worker_scratch", "maybe_auto_commit_archive")
        for case, names, how in (
            ("dispatch", ("reconcile_runtime_on_boot", "load_provider_report", "run_scan", "sync_coordination_files",
                          "poll_workers", "auto_materialize_discussion_planning", "reconcile_capacity_controller",
                          "consume_human_continuation_approvals", "process_release_lease_issuance",
                          "dispatch_ready_tasks", *late),
             {"watch": True, "booting": True}),
            ("planning", ("load_provider_report", "sync_coordination_files", "poll_workers",
                          "auto_materialize_discussion_planning", "dispatch_discussion_planning", *late),
             {"planning": True}),
        ):
            with self.subTest(case):
                stages = tuple((name, 70 * number) for number, name in enumerate(names, 1))
                ages, _snapshots, final = self._run_stages(stages, **how)
                # Each begins with the heartbeat that the one before published when it had finished.
                self.assertEqual(ages, dict.fromkeys(names, 0))
                self.assertEqual(final["supervisor"]["last_heartbeat_at"], at(stages[-1][1]))

    def _start_and_exit(self, fault):
        """The real ``main`` from the singleton lock to the exit cleanup; the state is on disk after each.

        ``fault`` says at which side of the atomic replace the save of the bootstrap fails, once.
        """
        exits, booted = [], []
        clock, fake_utc_now, _fake_monotonic = self._v23_clock(600)
        write = runtime_state.write_runtime_state
        faults = [fault] if fault else []

        def write_json(path, payload):
            now = faults.pop() if faults else None
            if now == "before the replace":
                raise OSError(28, "No space left on device")
            write(path, payload)
            if now == "after the replace":
                raise OSError(5, "Input/output error")

        def loop(*_args, **_kwargs):
            booted.append(json.loads(self.state_path.read_text())["supervisor"]["lifecycle"])

        args = SimpleNamespace(
            quiet=True, verbose=False, config=str(self.tmp_dir / "config.json"), clear_provider_pause=None,
            poll_interval=None, allow_fast_poll=False, once=True, no_watch=True, replay=False,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ))
            for name, value in (
                ("parse_args", lambda: args), ("authoritative_status_root", lambda: self.tmp_dir),
                ("load_config_for_status_root", lambda _root: self.config), ("runtime_selection_refusal", lambda: None),
                ("terminate_other_supervisors", lambda _config: None), ("install_termination_logging", lambda _config: None),
                ("load_discussion_planning_state", dict), ("loaded_runtime_provenance", lambda: PROVENANCE),
                ("compute_mode_occupancy", lambda *_args: {}), ("utc_now", fake_utc_now), ("run_once", loop),
                ("_SINGLETON_LOCK_HANDLE", None), ("SUPERVISOR_LOG_QUIET", True),
            ):
                stack.enter_context(patch.object(sv, name, value))
            stack.enter_context(patch.object(sv.atexit, "register", lambda *call: exits.append(call)))
            stack.enter_context(patch.object(runtime_state, "write_runtime_state", write_json))
            try:
                if fault:
                    with self.assertRaises(OSError):
                        sv.main()
                else:
                    self.assertEqual(sv.main(), 0)
                self.assertTrue((self.tmp_dir / "supervisor.pid").exists())
                clock[0] = 660
                ((cleanup, *cleanup_args),) = exits
                cleanup(*cleanup_args)
            finally:
                if sv._SINGLETON_LOCK_HANDLE is not None:
                    sv._SINGLETON_LOCK_HANDLE.close()
        self.assertFalse((self.tmp_dir / "supervisor.pid").exists())
        self.assertEqual(booted, [] if fault else ["starting"])

    def test_exit_cleanup_stops_only_the_record_of_its_own_process(self):
        start, boot_id = common.process_started(self.pid), Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        predecessors = {
            "same pid, started earlier": {"pid": self.pid, "started": start - 1, "boot_id": boot_id},
            "same pid and start, earlier boot": {"pid": self.pid, "started": start, "boot_id": "an-earlier-boot"},
            "same pid and start, boot not recorded": {"pid": self.pid, "started": start},
            "same pid, nothing recorded": None,
            "another pid": {"pid": self.pid + 1, "started": start - 1, "boot_id": boot_id},
            "no state yet": None,
        }
        for case, process in predecessors.items():
            for lifecycle in ("running", "stopping"):
                for fault in ("before the replace", "after the replace", None):
                    with self.subTest(case, lifecycle=lifecycle, fault=fault):
                        self.state_path.unlink(missing_ok=True)
                        if case != "no state yet":
                            self._seed_running_state()
                            disk = json.loads(self.state_path.read_text())
                            disk["supervisor"].update(
                                pid=process["pid"] if process else self.pid, process=process, lifecycle=lifecycle, last_loop_seq=7,
                            )
                            self.state_path.write_text(json.dumps(disk))
                        before = self.state_path.read_bytes() if self.state_path.exists() else None
                        self._start_and_exit(fault)
                        if fault == "before the replace":
                            # It never got to record itself: what is there is its predecessor's, or nothing.
                            self.assertEqual(self.state_path.read_bytes() if self.state_path.exists() else None, before)
                            continue
                        sup = json.loads(self.state_path.read_text())["supervisor"]
                        self.assertEqual(
                            (sup["pid"], sup["process"]["started"], sup["lifecycle"], sup["started_at"], sup["last_heartbeat_at"],
                             sup["last_loop_seq"]),
                            (self.pid, start, "stopping", at(600), at(660), 0),
                        )

    def test_a_record_of_an_earlier_boot_is_no_ones_now(self):
        self._seed_running_state()
        with ExitStack() as stack:
            stack.enter_context(patch.object(sv, "load_discussion_planning_state", return_value={}))
            stack.enter_context(patch.object(sv, "loaded_runtime_provenance", return_value=PROVENANCE))
            sv.bootstrap_supervisor_runtime_state(self.config)
        own = runtime_state.load_runtime_state(self.config)
        late = deepcopy(own)
        late["supervisor"]["process"]["boot_id"] = "an-earlier-boot"
        late["supervisor"].update(lifecycle="stopping", last_heartbeat_at=at(9000), last_loop_seq=9)
        before = json.loads(self.state_path.read_text())["supervisor"]
        for save in (runtime_state.save_runtime_state, sv._save_supervisor_heartbeat_state):
            save(self.config, deepcopy(late))
            self.assertEqual(json.loads(self.state_path.read_text())["supervisor"], before)
        # Its own save goes through.
        own["supervisor"]["last_loop_seq"] = 1
        runtime_state.save_runtime_state(self.config, own)
        self.assertEqual(json.loads(self.state_path.read_text())["supervisor"]["last_loop_seq"], 1)

    def test_v23_log_sinks_failing_with_the_disk_keep_the_loop_error(self):
        # H0 -> t=401 checkpoint H401 lands -> t=410 the stage raises -> the degraded write fails (ENOSPC)
        # and so does every console line, the 401s warning included.
        for case, failing_sinks in (("log writable", False), ("log on the same full disk", True)):
            with self.subTest(case):
                self.state_path.unlink(missing_ok=True)
                self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
                clock, fake_utc_now, fake_monotonic = self._v23_clock(0)
                real_write_json = runtime_state.write_runtime_state
                attempted = []

                def advance_to_401(*_args, clock=clock, **_kwargs):
                    clock[0] = 401.0
                    return False

                def fail_at_410(*_args, clock=clock, **_kwargs):
                    self.assertEqual(
                        json.loads(self.state_path.read_text())["supervisor"]["last_heartbeat_at"], "2026-01-01T00:06:41Z"
                    )
                    clock[0] = 410.0
                    raise RuntimeError("stage boom at 410")

                def full_disk_write(path, payload, real_write_json=real_write_json):
                    if Path(path) == self.state_path and payload.get("supervisor", {}).get("lifecycle") == "degraded":
                        raise OSError(28, "No space left on device")
                    return real_write_json(path, payload)

                def console(msg, attempted=attempted, failing_sinks=failing_sinks, **_kw):
                    attempted.append(msg)
                    if failing_sinks:
                        raise OSError(28, "No space left on device")

                with ExitStack() as stack:
                    stack.enter_context(patch.object(runtime_state, "write_runtime_state", side_effect=full_disk_write))
                    self._run_once_context(
                        stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=[],
                        stage_side_effects={"sync_coordination_files": advance_to_401, "poll_workers": fail_at_410},
                    )
                    stack.enter_context(patch.object(sv, "console_log", side_effect=console))
                    with self.assertRaisesRegex(RuntimeError, "stage boom at 410"):
                        sv.run_once(self.config, watch=False, once=True)

                self.assertTrue(any("degraded state persistence failed: OSError" in line for line in attempted), attempted)
                warnings = [line for line in attempted if "WARNING heartbeat lag exceeded threshold" in line]
                self.assertEqual(len(warnings), 1, attempted)
                self.assertIn("401.0s > 240.0s", warnings[0])
                disk = json.loads(self.state_path.read_text())["supervisor"]
                self.assertEqual((disk["lifecycle"], disk["last_heartbeat_at"]), ("running", "2026-01-01T00:06:41Z"))

    def test_v23_warning_sink_failure_after_a_good_loop_is_not_hidden(self):
        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        clock, fake_utc_now, fake_monotonic = self._v23_clock(0)

        def advance_to_401(*_args, **_kwargs):
            clock[0] = 401.0
            return False

        def console(msg, **_kw):
            if "WARNING heartbeat lag" in msg:
                raise OSError(28, "No space left on device")

        with ExitStack() as stack:
            self._run_once_context(
                stack, fake_utc_now=fake_utc_now, fake_monotonic=fake_monotonic, logged_lines=[],
                stage_side_effects={"sync_coordination_files": advance_to_401},
            )
            stack.enter_context(patch.object(sv, "console_log", side_effect=console))
            with self.assertRaises(OSError):
                sv.run_once(self.config, watch=False, once=True)
        disk = json.loads(self.state_path.read_text())["supervisor"]
        self.assertEqual(disk["last_successful_loop_at"], "2026-01-01T00:06:41Z")


class ClearProviderPauseLateWriteTest(unittest.TestCase):
    """v23 item 2: the real --clear-provider-pause caller saves after the main process changed the same records."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        orch = self.repo / ".orchestrator"
        orch.mkdir(parents=True)
        self.cfg_path = orch / "config.json"
        self.cfg_path.write_text(json.dumps({
            "paths": {
                "state_file": ".orchestrator/state.json",
                "event_queue": ".orchestrator/event-queue.jsonl",
                "activity_log": ".orchestrator/ai-activity-log.jsonl",
                "approval_queue": ".orchestrator/approvals.json",
            },
            "providers": {"codex": {"delivery_mode": "codex", "quota_group": "codex"}},
            "agents": {"codex": {"id": "codex", "provider": "codex"}},
        }), encoding="utf-8")
        self.config = sv.anchor_config_paths(sv.load_config(self.cfg_path), self.repo)
        self.state_path = orch / "state.json"
        self.approvals_path = orch / "approvals.json"
        events = [{"event_id": eid, "task_id": tid, "target_agent": "codex", "provider": "codex",
                   "reason": "owned_in_progress_dispatch", "message": "m"}
                  for eid, tid in (("evt-1", "TASK-1"), ("evt-2", "TASK-2"))]
        (orch / "event-queue.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        self.approvals_path.write_text(json.dumps({"pending": [], "history": []}), encoding="utf-8")
        state = runtime_state.default_state()
        state["provider_guardrails"]["dispatch_pauses"]["codex"] = {
            "provider": "codex", "paused_at": "2026-09-11T01:37:15Z",
            "blocked_until": "2026-09-11T02:37:15Z", "failure_kind": "quota_terminal",
        }
        for run_id, evt, task in (("run-1", "evt-1", "TASK-1"), ("run-2", "evt-2", "TASK-2")):
            state["workers"][run_id] = {
                "run_id": run_id, "status": "running", "provider": "codex", "task_id": task,
                "queue_event_id": evt, "deferred_action": None, "last_event_at": "2026-09-11T01:30:00Z",
            }
            state["queue"]["events"][evt] = {"status": "started", "run_id": run_id, "attempt_count": 1}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def main_process_waits_for_approval(self):
        """What poll_workers does for run-1 once its approval is pending (worker_lifecycle)."""
        self.approvals_path.write_text(json.dumps({"pending": [{
            "approval_id": "appr-1", "worker_run_id": "run-1", "created_at": "2026-09-11T01:40:00Z",
            "status": "pending", "task_id": "TASK-1", "provider": "codex",
        }], "history": []}), encoding="utf-8")
        state = runtime_state.load_runtime_state(self.config)
        worker = state["workers"]["run-1"]
        worker["status"] = "waiting_approval"
        worker["deferred_action"] = "appr-1"
        worker["last_event_at"] = "2026-09-11T01:40:00Z"
        runtime_state.queue_event_record(state, "evt-1")["status"] = "manual_pending"
        runtime_state.save_runtime_state(self.config, state)

    def run_cli(self):
        real_clear = sv.clear_provider_dispatch_pause

        def clear_after_main_process_wrote(config, state, provider):
            # The CLI has read its snapshot; the main process writes before the CLI saves.
            self.main_process_waits_for_approval()
            return real_clear(config, state, provider)

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {}, clear=True))
            stack.enter_context(patch("sys.argv", ["supervisor.py", "--config", str(self.cfg_path),
                                                   "--clear-provider-pause", "codex", "--quiet"]))
            stack.enter_context(patch.object(sv, "authoritative_status_root", return_value=None))
            stack.enter_context(patch.object(sv, "provider_auth_identity_hash", return_value="auth-hash"))
            stack.enter_context(patch.object(sv, "clear_provider_dispatch_pause", clear_after_main_process_wrote))
            self.assertEqual(sv.main(), 0)
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_late_cli_write_keeps_approval_queue_and_clearance(self):
        saved = self.run_cli()
        worker = saved["workers"]["run-1"]
        self.assertEqual((worker["status"], worker["deferred_action"], worker["last_event_at"]),
                         ("waiting_approval", "appr-1", "2026-09-11T01:40:00Z"))
        self.assertEqual(saved["queue"]["events"]["evt-1"]["status"], "manual_pending")
        self.assertEqual(saved["queue"]["events"]["evt-1"]["run_id"], "run-1")
        guardrails = saved["provider_guardrails"]
        self.assertNotIn("codex", guardrails["dispatch_pauses"])
        self.assertIn("codex", guardrails["cleared_pauses"])
        # What neither writer touched stays as it was.
        self.assertEqual(saved["workers"]["run-2"]["status"], "running")
        self.assertEqual(saved["queue"]["events"]["evt-2"]["status"], "started")
        # And the next native read sees the same.
        reread = runtime_state.load_runtime_state(self.config)
        self.assertEqual(reread["workers"]["run-1"]["status"], "waiting_approval")
        self.assertEqual(reread["queue"]["events"]["evt-1"]["status"], "manual_pending")

    def test_watchdog_entering_safe_mode_late_writes_nothing_else(self):
        self.config["watchdog"] = {
            "state_file": str(self.repo / "watchdog-state.json"), "metrics_file": str(self.repo / "metrics.jsonl"),
        }
        resource = {"disk_free_gb": 10.0, "disk_used_percent": 50.0, "memory_available_mb": 4096, "load_1m": 1.0,
                    "active_worker_count": 0, "state_parent_writable": True}
        on_disk = []

        def main_process_goes_on(*_args):
            # The watchdog has read its snapshot and has not decided yet.
            self.main_process_waits_for_approval()
            state = runtime_state.load_runtime_state(self.config)
            state["workers"].pop("run-2")
            state["workers"]["run-3"] = {"run_id": "run-3", "status": "completed", "last_event_at": at(0)}
            state["supervisor"].update(pid=77, lifecycle="running", last_heartbeat_at=at(60), last_loop_seq=3)
            state["ready_dispatcher"] = {"dispatch_cursor": 5, "dispatch_cursor_revision": 9}
            self.assertTrue(sv.clear_provider_dispatch_pause(self.config, state, "codex"))
            runtime_state.save_runtime_state(self.config, state)
            on_disk.append(json.loads(self.state_path.read_text(encoding="utf-8")))
            return resource

        approvals = []
        with (
            patch.object(supervisor_watchdog, "resource_snapshot", main_process_goes_on),
            patch.object(supervisor_watchdog, "start_supervisor", lambda *_args: (4242, None)),
            patch.object(sv, "provider_auth_identity_hash", return_value="auth-hash"),
        ):
            result = supervisor_watchdog.run_watchdog(self.config, restart=True)
            approvals.append(self.approvals_path.read_bytes())
        self.assertEqual((result["decision"], result["new_pid"]), ("restart_supervisor", 4242))
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        before = on_disk[0]
        self.assertEqual((saved["workers"]["run-1"]["status"], saved["workers"]["run-1"]["deferred_action"]),
                         ("waiting_approval", "appr-1"))
        self.assertEqual(saved["queue"]["events"]["evt-1"]["status"], "manual_pending")
        decided = {name: saved["watchdog"][name] for name in (*runtime_state.SAFE_MODE_FIELDS, "last_decision")}
        self.assertTrue(all(decided.values()), decided)
        before["watchdog"].update(decided)
        self.assertEqual(saved, before)
        self.assertEqual([entry["approval_id"] for entry in json.loads(approvals[0])["pending"]], ["appr-1"])

    def test_a_writer_that_changed_the_record_still_merges_as_before(self):
        # The digest only decides for a record left as read; a changed one keeps the existing merge.
        disk = runtime_state.load_runtime_state(self.config)
        mine = runtime_state.load_runtime_state(self.config)
        disk["workers"]["run-2"]["status"] = "completed"
        runtime_state.save_runtime_state(self.config, disk)
        mine["workers"]["run-2"]["note"] = "mine"
        runtime_state.save_runtime_state(self.config, mine)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["workers"]["run-2"]["status"], "completed")
        self.assertEqual(saved["workers"]["run-2"]["note"], "mine")
