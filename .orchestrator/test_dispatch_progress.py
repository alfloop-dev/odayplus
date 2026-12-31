import json
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import runtime_state
import supervisor as sv
import supervisor_watchdog
import watch_events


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
        merged_takeover = runtime_state.merge_runtime_states(disk, takeover)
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

    def _run_once_context(self, stack, *, fake_utc_now, fake_monotonic, logged_lines, stage_side_effects=None, watch=False):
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
        if watch:
            stack.enter_context(patch.object(sv, "enqueue_runtime_events_enabled", return_value=True))
            stack.enter_context(patch.object(sv, "run_scan", return_value=False))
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
                stack.enter_context(patch.object(sv, name, side_effect=side_effects[name]))
            elif name != "check_branch_drift":
                stack.enter_context(patch.object(sv, name, return_value=False))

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

    def test_run_once_end_lock_wait_t0_t200_t401_warns_preserves_duration_and_chains_next_loop(self):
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
        self.assertEqual(observed_stale["disk_hb"], "2026-01-01T00:00:00Z")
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
        self.assertEqual(final_sup["last_heartbeat_at"], "2026-01-01T00:06:41Z")

        # Next loop immediately starting at t=401 sees 0.0s lag and no warning.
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

        real_write_json = runtime_state.write_json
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
                patch.object(runtime_state, "write_json", side_effect=delayed_start_write)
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

        real_write_json = runtime_state.write_json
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
                patch.object(runtime_state, "write_json", side_effect=delayed_start_write)
            )
            self._run_once_context(
                stack,
                fake_utc_now=fake_utc_now,
                fake_monotonic=fake_monotonic,
                logged_lines=logged_lines,
                stage_side_effects={"sync_coordination_files": advance_to_500},
            )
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
        real_write_json = sv.write_json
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
            stack.enter_context(patch.object(sv, "write_json", side_effect=delayed_cp_write))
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
        real_write_json = runtime_state.write_json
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

        def advance_post_checkpoint(*_args, **_kwargs):
            clock[0] = 200.0
            return False

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(runtime_state, "write_json", side_effect=delayed_end_write)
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

        # Next loop at t=581 warns 381.0s because disk genuinely held H200.
        clock[0] = 581.0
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
        self.assertIn("381.0s > 240.0s", next_warnings[0])

    def test_run_once_degraded_end_write_delay_warns_and_chains_cross_loop(self):
        base_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        clock = [0.0]

        def fake_utc_now():
            return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

        def fake_monotonic():
            return 1000.0 + clock[0]

        self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
        real_write_json = runtime_state.write_json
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
                patch.object(runtime_state, "write_json", side_effect=delayed_end_write)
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
                    patch.object(runtime_state, "write_json", side_effect=OSError("disk full"))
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

        # Case 2: Checkpoint write fails at t=200 -> owner and pulses stay at H0 -> degraded end at t=401 warns 401.0s.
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
                patch.object(sv, "write_json", side_effect=OSError("fsync failed")),
            ):
                with self.assertRaisesRegex(OSError, "fsync failed"):
                    sv.checkpoint_dispatch_progress(self.config, owner_state, pulses)
            self.assertEqual(owner_state["supervisor"]["last_heartbeat_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(pulses, [])

            clock[0] = 0.0
            logged_lines = []

            def advance_sync(*_args, **_kwargs):
                clock[0] = 200.0
                return False

            def fail_cp_write(_path, _payload):
                # Stall before failing atomic replace until t=401; degraded end must see 401.0s gap.
                clock[0] = 401.0
                raise OSError("cp fail")

            with ExitStack() as stack:
                stack.enter_context(patch.object(sv, "write_json", side_effect=fail_cp_write))
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects={"sync_coordination_files": advance_sync},
                )
                with self.assertRaisesRegex(OSError, "cp fail"):
                    sv.run_once(self.config, watch=False, once=True)
            warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
            self.assertEqual(len(warnings), 1, logged_lines)
            self.assertIn("401.0s > 240.0s", warnings[0])

        # Case 3: Success end write fails at t=200 -> falls into degraded endpoint at t=401 and warns 401.0s.
        with self.subTest(case="success_end_write_failure"):
            self.state_path.unlink(missing_ok=True)
            self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
            clock = [0.0]

            def fake_utc_now():
                return (base_dt + timedelta(seconds=clock[0])).strftime("%Y-%m-%dT%H:%M:%SZ")

            def fake_monotonic():
                return 1000.0 + clock[0]

            real_write_json = runtime_state.write_json
            failed_once = [False]
            logged_lines = []

            def fail_success_end(path, payload):
                if not failed_once[0] and Path(path) == self.state_path and clock[0] == 200.0:
                    failed_once[0] = True
                    clock[0] = 401.0
                    raise OSError("replace failed")
                return real_write_json(path, payload)

            def advance_to_200(*_args, **_kwargs):
                clock[0] = 200.0
                return False

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(runtime_state, "write_json", side_effect=fail_success_end)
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

            real_write_json = runtime_state.write_json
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
                    patch.object(runtime_state, "write_json", side_effect=delayed_start_write)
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
        real_write_json = runtime_state.write_json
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
            stack.enter_context(patch.object(runtime_state, "write_json", side_effect=fail_degraded_write))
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

            real_write_json = runtime_state.write_json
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
                stack.enter_context(patch.object(runtime_state, "write_json", side_effect=maybe_fail_degraded))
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
            ("success_end", "before", "2026-01-01T00:06:41Z", "401.0s > 240.0s", None),
            ("success_end", "after", "2026-01-01T00:06:41Z", "401.0s > 240.0s", None),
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

            real_write_json = runtime_state.write_json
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
                    clock[0] = 401.0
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
                stack.enter_context(patch.object(runtime_state, "write_json", side_effect=inject_write))
                stack.enter_context(
                    patch.object(runtime_state, "_remember_read_base", side_effect=inject_post_save)
                )
                stack.enter_context(patch.object(sv, "write_json", side_effect=inject_cp_write))
                self._run_once_context(
                    stack,
                    fake_utc_now=fake_utc_now,
                    fake_monotonic=fake_monotonic,
                    logged_lines=logged_lines,
                    stage_side_effects=stage_effects,
                )
                expected_cls = RuntimeError if point == "degraded_end" else OSError
                with self.assertRaisesRegex(expected_cls, expected_err):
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

    def test_v23_log_sinks_failing_with_the_disk_keep_the_loop_error(self):
        # H0 -> t=401 checkpoint H401 lands -> t=410 the stage raises -> the degraded write fails (ENOSPC)
        # and so does every console line, the 401s warning included.
        for case, failing_sinks in (("log writable", False), ("log on the same full disk", True)):
            with self.subTest(case):
                self.state_path.unlink(missing_ok=True)
                self._seed_running_state(heartbeat="2026-01-01T00:00:00Z")
                clock, fake_utc_now, fake_monotonic = self._v23_clock(0)
                real_write_json = runtime_state.write_json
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
                    stack.enter_context(patch.object(runtime_state, "write_json", side_effect=full_disk_write))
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
