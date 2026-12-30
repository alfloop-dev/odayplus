import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import supervisor as sv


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
        warnings = [line for line in logged_lines if "WARNING heartbeat lag exceeded threshold" in line]
        self.assertEqual(len(warnings), 1, logged_lines)
        self.assertIn("420.0s > 240.0s", warnings[0])
        self.assertEqual(sup["last_loop_duration_ms"], 681000)
        self.assertEqual(sup["slowest_stage"], "scan_coordination_and_poll")
        self.assertEqual(sup["slowest_stage_duration_ms"], 420000)
