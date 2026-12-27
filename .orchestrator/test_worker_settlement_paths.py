#!/usr/bin/env python3
"""Pin the deliberate divergence between the two worker-settlement paths.

`reconcile_runtime_on_boot` and `poll_workers` call almost the same helpers --
39 of 40 overlap -- which makes them look like a duplicate awaiting removal. They
are not. Measured across representative worker states, five of eight outcomes
differ, and the differences are structural rather than drift:

  * `reconcile_runtime_on_boot` gates on
    `missing_process = status in {"running", "stalled"} and not alive`, so it
    does not touch a worker parked in `waiting_approval` or `retry_backoff`. It
    leaves those for the normal poll, which can correlate approvals first.
  * It contains none of `is_transient_worker_failure`,
    `maybe_trigger_retry_or_fallback`, `higher_priority_ready_task_exists`,
    `worker_supports_approval_resume` or `resume_claude_worker`. A worker left
    behind by a supervisor that is no longer running is settled conservatively --
    failed, and re-dispatched by the normal scheduler -- rather than resumed
    against retry/backoff state whose timestamps predate the restart.

Merging the two behind an `at_boot` flag would thread these five decisions
through a 758-line function; two narrow functions state the intent better. What
was missing was any statement of WHICH outcomes are supposed to differ, so this
file is that statement. A change that accidentally aligns the paths fails here
and has to argue its case.

The counterpart guard is `test_boot_reconciliation_runs_once_per_process`: boot
settlement must run once per process, so these conservative outcomes apply to the
restart seam only and never to steady state.
"""
from __future__ import annotations

import copy
import itertools
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import supervisor

TASK = {"id": "T-1", "status": "in_progress", "owner": "Claude", "reviewer": "Codex"}
STATUS = {"tasks": [TASK]}
# The assignment-moved drop is only reachable for a dead worker whose runner
# exited cleanly and whose task already reached a terminal board status --
# anything else is claimed by the supersede branch above it.
DONE_STATUS = {"tasks": [{**TASK, "status": "done"}]}
REQUEST_SNAPSHOT = {
    "message": "go",
    "provider": "claude",
    "agent_id": "claude",
    "task_id": "T-1",
    "target_agent": "Claude",
    "delivery_mode": "claude_cli",
    "context_files": [],
    "target_files": [],
    "metadata": {},
    "reason": "task_in_progress",
}


class WorkerSettlementPathTests(unittest.TestCase):
    """Outcome-level contract for the boot path versus the steady-state path."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.logs = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        # No host config or runtime files: even the legacy settlement cases
        # must be safe to run inside a supervisor-launched worktree.
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        self.config["paths"] = {
            key: str(root / Path(str(value)).name) for key, value in self.config["paths"].items()
        }
        self.config["paths"]["evidence_dir"] = str(root / "evidence")
        for target, value in (
            ("load_provider_report", {}),
            ("load_approval_state", {"pending": [], "history": []}),
            ("load_event_queue", []),
            ("worker_writers_are_alive", False),
            ("terminate_worker_pid", None),
        ):
            patcher = mock.patch.object(supervisor, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("_STATE_PATH", "_LEGACY_STATE_PATH"):
            patcher = mock.patch.object(supervisor.model_rotation, name, root / "model-cooldown.json")
            patcher.start()
            self.addCleanup(patcher.stop)

    def _log(self, name: str, text: str) -> str:
        path = self.logs / f"{name}.log"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def _worker(self, **overrides) -> dict:
        worker = {
            "run_id": "run-1",
            "status": "running",
            "task_id": "T-1",
            "provider": "claude",
            "agent_id": "claude",
            "target_agent": "Claude",
            "queue_event_id": "evt-1",
            "pid": 999999,  # not a live process
            "retry_count": 0,
            "attempt_count": 1,
            "reason": "task_in_progress",
            "request_snapshot": dict(REQUEST_SNAPSHOT),
        }
        worker.update(overrides)
        return worker

    def _settle(self, path, worker: dict, *, pid_alive: bool | None = None) -> tuple[str, str]:
        """Run one settlement path over one worker; return (worker status, queue status)."""
        state, _activity = self._run_settlement(path, worker, pid_alive=pid_alive)
        settled = state["workers"].get("run-1", {})
        return str(settled.get("status")), str(state["queue"]["events"]["evt-1"].get("status"))

    def _run_settlement(
        self,
        path,
        worker: dict,
        *,
        pid_alive: bool | None = None,
        status_doc: dict = STATUS,
        later_status_doc: dict | None = None,
        assignment_matches: bool | None = True,
        state: dict | None = None,
    ) -> tuple[dict, mock.Mock]:
        """Run one settlement path; return the mutated state and the activity-log mock.

        Pass the returned `state` back in to poll the same run again.
        `later_status_doc` is what the board says once the tick has read it;
        `assignment_matches=None` leaves the real assignment predicate in place.
        """
        if state is None:
            state = {
                "workers": {"run-1": copy.deepcopy(worker)},
                "queue": {"events": {"evt-1": {"status": "started"}}},
                "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
            }
        boards = itertools.chain([status_doc], itertools.repeat(later_status_doc or status_doc))
        config = self.config
        activity_log = mock.patch.object(supervisor, "write_activity_log")
        patches = [
            mock.patch.object(supervisor, "load_status", side_effect=lambda *_a, **_kw: next(boards)),
            mock.patch.object(supervisor, "higher_priority_ready_task_exists", return_value=False),
            activity_log,
            mock.patch.object(supervisor, "console_log"),
            mock.patch.object(supervisor, "start_worker_for_request", return_value=(True, "run-2", None)),
            # Reassignment depends on `worker_reassignment.owner_fallbacks`, which
            # differs between this host's config and the bootstrapped example CI
            # uses -- an earlier version of this file asserted an outcome that only
            # held under one of them. These tests are about which STATUSES each path
            # reaches and whether it retries, so hold reassignment policy still.
        ]
        if assignment_matches is not None:
            patches.append(
                mock.patch.object(
                    supervisor, "worker_matches_current_assignment", return_value=assignment_matches
                )
            )
        if pid_alive is not None:
            patches.append(mock.patch.object(supervisor, "pid_is_alive", return_value=pid_alive))
        started = [patch.start() for patch in patches]
        try:
            path(config, state)
        finally:
            for patch in patches:
                patch.stop()
        return state, started[patches.index(activity_log)]

    def test_dead_running_worker_preserves_worktree_before_failure_settlement(self) -> None:
        worker = self._worker()
        with mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve:
            self.assertEqual(
                self._settle(supervisor.poll_workers, worker, pid_alive=False),
                ("failed", "failed"),
            )
        preserve.assert_called_once()
        self.assertEqual(preserve.call_args.kwargs["trigger"], "missing_process")

    def test_failed_runner_marker_settles_without_refreshing_lease(self) -> None:
        worker = self._worker(runner_status="failed", exit_code=1)
        with (
            mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve,
            mock.patch.object(supervisor, "refresh_worker_lease") as refresh,
            mock.patch.object(supervisor, "terminate_worker_pid") as terminate,
        ):
            self.assertEqual(
                self._settle(supervisor.poll_workers, worker, pid_alive=True),
                ("failed", "failed"),
            )
        refresh.assert_not_called()
        terminate.assert_called_once_with(999999)
        preserve.assert_called_once()
        self.assertEqual(preserve.call_args.kwargs["trigger"], "runner_failed")

    def test_failed_runner_marker_file_is_settled_before_terminal_skip(self) -> None:
        status_path = self.logs / "failed-runner-status.json"
        status_path.write_text('{"status": "failed", "exit_code": 1}', encoding="utf-8")
        worker = self._worker(status="completed", runner_status_path=str(status_path))
        with (
            mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve,
            mock.patch.object(supervisor, "refresh_worker_lease") as refresh,
            mock.patch.object(supervisor, "terminate_worker_pid") as terminate,
        ):
            self.assertEqual(
                self._settle(supervisor.poll_workers, worker, pid_alive=True),
                ("failed", "failed"),
            )
        refresh.assert_not_called()
        terminate.assert_called_once_with(999999)
        preserve.assert_called_once()
        self.assertEqual(preserve.call_args.kwargs["trigger"], "runner_failed")

    def test_unsettled_failed_lifecycle_record_is_not_skipped(self) -> None:
        worker = self._worker(status="failed", last_error="runner failed before queue settlement")
        with mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve:
            self.assertEqual(
                self._settle(supervisor.poll_workers, worker, pid_alive=False),
                ("failed", "failed"),
            )
        preserve.assert_called_once()
        self.assertEqual(preserve.call_args.kwargs["trigger"], "runner_failed")

    def _assignment_moved_worker(self, name: str) -> dict:
        """A dead worker that the poll drops because its task moved on."""
        workspace = self.logs / name
        workspace.mkdir(exist_ok=True)
        return self._worker(
            status="fallback",
            workspace_path=str(workspace),
            runner_status="success",
            exit_code=0,
        )

    def test_assignment_moved_dead_worker_preserves_its_worktree_exactly_once(self) -> None:
        """The call in front of `workers.pop` is an ordering net, not a second backup.

        `preserve_dead_worker_worktree` is not idempotent: each call mints a
        fresh UUID backup directory and writes another `worker_death_worktree_*`
        entry. Every worker reaching the assignment-moved drop is already dead,
        so the poll preserved it on the way in; the direct call kept ahead of
        the pop (pinned at the source level by
        `test_the_orphan_path_preserves_before_the_record_disappears`) has to be
        gated on that, or the one path that exists as a safety net doubles the
        backup instead.
        """
        worker = self._assignment_moved_worker("assignment-moved-workspace")
        with mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve:
            state, _activity = self._run_settlement(
                supervisor.poll_workers,
                worker,
                pid_alive=False,
                status_doc=DONE_STATUS,
                assignment_matches=False,
            )
        self.assertEqual(
            preserve.call_count,
            1,
            "a dead worker whose assignment moved must be preserved once, not once per "
            f"drop site; triggers were {[call.kwargs.get('trigger') for call in preserve.call_args_list]}",
        )
        self.assertNotIn("run-1", state["workers"], "the stale record should have been dropped")
        self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "completed")

    def test_assignment_moved_dead_worker_records_one_preservation_outcome(self) -> None:
        """Same guarantee, observed through the real helper rather than a mock.

        The duplicate was only visible in its side effects -- a second backup
        directory and a second activity entry -- so assert on the side effect
        the helper always produces, whether or not it found anything to save.
        """
        worker = self._assignment_moved_worker("assignment-moved-logged-workspace")
        _state, activity = self._run_settlement(
            supervisor.poll_workers,
            worker,
            pid_alive=False,
            status_doc=DONE_STATUS,
            assignment_matches=False,
        )
        preservation_entries = [
            call.args[1]
            for call in activity.call_args_list
            if len(call.args) > 1
            and str((call.args[1] or {}).get("type", "")).startswith("worker_death_worktree_")
        ]
        self.assertEqual(
            len(preservation_entries),
            1,
            f"expected one preservation outcome per dead worker, got {preservation_entries}",
        )

    def test_non_isolated_blocked_owner_is_still_superseded_by_the_real_predicate(self) -> None:
        """No checkout means no local proof, so the strict predicate decides as before."""
        blocked = {"tasks": [{**TASK, "status": "blocked", "waiting_for": "Codex"}]}
        worker = self._worker(runner_status="completed", exit_code=0)
        state = {
            "workers": {"run-1": copy.deepcopy(worker)},
            "queue": {"events": {"evt-1": {"status": "started"}}},
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
        }
        config = self.config
        with (
            mock.patch.object(supervisor, "load_status", return_value=blocked),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "console_log"),
            mock.patch.object(supervisor, "pid_is_alive", return_value=False),
            mock.patch.object(supervisor, "higher_priority_ready_task_exists", return_value=False),
        ):
            supervisor.poll_workers(config, state)
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
        self.assertNotIn("progress_outcome", state["workers"]["run-1"])

    def test_boot_does_not_retry_a_transient_failure(self) -> None:
        """Both paths settle the failure for a Supervisor decision."""
        worker = self._worker(log_path=self._log("t", "Error: 429 rate limit exceeded, try again later\n"))
        self.assertEqual(self._settle(supervisor.reconcile_runtime_on_boot, worker)[0], "failed")
        self.assertEqual(self._settle(supervisor.poll_workers, worker)[0], "failed")

    def test_boot_leaves_an_approval_parked_worker_alone(self) -> None:
        """`missing_process` covers only running/stalled; the poll correlates approvals."""
        worker = self._worker(status="waiting_approval", log_path=self._log("w", ""))
        self.assertEqual(self._settle(supervisor.reconcile_runtime_on_boot, worker)[0], "waiting_approval")
        self.assertEqual(self._settle(supervisor.poll_workers, worker)[0], "failed")

    def test_boot_leaves_a_backoff_worker_alone(self) -> None:
        worker = self._worker(status="retry_backoff", log_path=self._log("b", ""))
        self.assertEqual(self._settle(supervisor.reconcile_runtime_on_boot, worker)[0], "retry_backoff")
        self.assertEqual(self._settle(supervisor.poll_workers, worker)[0], "failed")

    def test_both_paths_agree_on_a_terminal_quota_failure(self) -> None:
        """Where the outcome should NOT differ, it does not.

        With reassignment held still, a terminal quota failure settles the same way
        on both paths -- the classification is shared, only the retry/resume
        branches around it differ.
        """
        worker = self._worker(log_path=self._log("q", "Error: you have exhausted your capacity for model\n"))
        self.assertEqual(
            self._settle(supervisor.reconcile_runtime_on_boot, worker),
            self._settle(supervisor.poll_workers, worker),
        )

    def test_both_paths_agree_on_a_silent_exit(self) -> None:
        worker = self._worker(log_path=self._log("e", ""))
        self.assertEqual(
            self._settle(supervisor.reconcile_runtime_on_boot, worker),
            self._settle(supervisor.poll_workers, worker),
        )

    APPROVAL_ID = "ap-1"
    MOVED_STATUS = {"tasks": [{**TASK, "owner": "Codex", "reviewer": "Claude2"}]}
    LEASE_END = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()

    def _parked_worker(self, **overrides) -> dict:
        fields = {
            "status": "waiting_approval",
            "session_id": "sess-1",
            "last_approval_id": None,
            "deferred_action": self.APPROVAL_ID,
            "reason": "owned_in_progress_dispatch",
            "request_snapshot": {**REQUEST_SNAPSHOT, "reason": "owned_in_progress_dispatch"},
            "deferred_tool_use": {"id": "toolu-1", "name": "Bash", "input": {"command": "docker ps"}},
            **overrides,
        }
        return self._worker(**fields)

    def _poll_approval(
        self,
        decision: str | None,
        worker: dict | None = None,
        *,
        resume=None,
        used: bool = False,
        used_during_poll: bool = False,
        **settlement,
    ) -> tuple[dict, list[dict], mock.Mock]:
        """Poll once with the run's approval pending (`None`) or decided.

        `used` is the queue's own record that an allow was spent;
        `used_during_poll` spends it after the tick has read the queue.
        """
        approval = {
            "approval_id": self.APPROVAL_ID,
            "worker_run_id": "run-1",
            "tool_use_id": "toolu-1",
            "tool_name": "Bash",
            "tool_input": {"command": "docker ps"},
            "status": "resolved" if decision else "pending",
            "decision": decision,
            "resume_override_active": decision == "allow",
            "resume_override_consumed_at": "2026-12-24T00:00:00Z" if used else None,
        }

        def relaunch(_config, target, _report, *, approval):
            # What the real one does to the record: a second process takes it over.
            target.update(status="running", pid=target["pid"] + 1, deferred_action=None, deferred_tool_use=None)
            return {"command": ["claude", "--resume", "sess-1"]}

        approvals = {
            "pending": [] if decision else [approval],
            "history": [approval] if decision else [],
        }
        later = approvals
        if used_during_poll:
            later = {"pending": [], "history": [{**approval, "resume_override_consumed_at": "2026-12-24T00:00:00Z"}]}
        reads = itertools.chain([approvals], itertools.repeat(later))
        with (
            mock.patch.object(supervisor, "load_approval_state", side_effect=lambda *_a, **_kw: next(reads)),
            mock.patch.object(supervisor, "provider_uses_claude_cli", return_value=True),
            mock.patch.object(supervisor, "resume_claude_worker", side_effect=resume or relaunch) as resumed,
        ):
            state, activity = self._run_settlement(supervisor.poll_workers, worker or {}, **settlement)
        return state, [call.args[1] for call in activity.call_args_list], resumed

    def _leased(self, worker: dict) -> dict:
        """Give the worker a fresh heartbeat and a lease that only a renewal extends past `LEASE_END`."""
        return {**worker, "last_heartbeat_at": datetime.now(UTC).isoformat(), "lease_expires_at": self.LEASE_END}

    def _assert_original_keeps_its_slot(self, state: dict, status: str, *, renewed: bool = True) -> None:
        self.assertEqual(list(state["workers"]), ["run-1"])
        tracked = state["workers"]["run-1"]
        self.assertEqual((tracked["status"], tracked["pid"]), (status, 999999))
        record = state["queue"]["events"]["evt-1"]
        self.assertNotIn(record["status"], {"queued", "completed", "failed", "done"})
        self.assertNotIn("lease_released_at", record)
        if renewed:
            lease_end = datetime.fromisoformat(tracked["lease_expires_at"])
            self.assertGreater(lease_end, datetime.fromisoformat(self.LEASE_END))
            self.assertEqual(record["lease_owner"], "run-1")

    def _decide_live_worker(self, decision: str) -> dict:
        """Park a live worker on its approval, decide it, and poll it while it carries on."""
        with mock.patch.object(supervisor, "terminate_worker_pid") as terminate:
            worker = self._leased(self._worker(session_id="sess-1"))
            state, _entries, _resume = self._poll_approval(None, worker, pid_alive=True)
            self._assert_original_keeps_its_slot(state, "waiting_approval")
            self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "manual_pending")

            for poll in (1, 2, 3):
                # The MCP server marks an allow used once it has answered with it.
                state, entries, resume = self._poll_approval(
                    decision, state=state, pid_alive=True, used=decision == "allow" and poll > 1
                )
                tracked = state["workers"]["run-1"]
                resume.assert_not_called()
                self._assert_original_keeps_its_slot(state, "running")
                # An allow stays open until the queue shows it was used.
                self.assertEqual(tracked.get("last_approval_id"), self.APPROVAL_ID if decision == "deny" else None)
                self.assertIsNone(tracked["deferred_action"])
                self.assertIsNone(tracked["deferred_tool_use"])
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "started", f"poll {poll}")
                self.assertFalse({entry["type"] for entry in entries} & {"worker_resumed", "worker_failed"})
            terminate.assert_not_called()
        return state

    def test_live_worker_continues_in_its_own_process_after_either_decision(self) -> None:
        """The waiting MCP call answers the live session; the poll only records it."""
        for decision in ("allow", "deny"):
            with self.subTest(decision):
                self._decide_live_worker(decision)

    def _assert_exit_settles_once(self, decision: str, exit_record: dict, settled: str, **settlement) -> dict:
        """Let the decided worker's own process exit; return the one entry that settled it."""
        state = self._decide_live_worker(decision)
        state["workers"]["run-1"].update(exit_record)
        settlements, released = [], set()
        for poll in (1, 2, 3):
            state, entries, resume = self._poll_approval(
                decision, state=state, pid_alive=False, used=decision == "allow", **settlement
            )
            resume.assert_not_called()
            self.assertEqual(list(state["workers"]), ["run-1"])
            tracked = state["workers"]["run-1"]
            self.assertEqual((tracked["status"], tracked["pid"]), (settled, 999999), f"poll {poll}")
            record = state["queue"]["events"]["evt-1"]
            self.assertEqual((record["status"], record["lease_owner"]), (settled, "run-1"), f"poll {poll}")
            released.add(record["lease_released_at"])
            settlements += [e for e in entries if e["type"] in {"worker_completed", "worker_failed", "worker_resumed"}]
        self.assertEqual(len(released), 1)
        self.assertEqual([entry["type"] for entry in settlements], [f"worker_{settled}"])
        return settlements[0]

    def test_decided_worker_that_finishes_normally_is_completed_and_never_resumed(self) -> None:
        """A denied tool call is only an answer: the session may still finish its task."""
        for decision in ("allow", "deny"):
            with self.subTest(decision):
                self._assert_exit_settles_once(
                    decision, {"runner_status": "completed", "exit_code": 0}, "completed", status_doc=DONE_STATUS
                )

    def test_denied_worker_that_fails_later_is_settled_by_its_own_exit(self) -> None:
        for name, exit_record in (
            ("failed runner", {"runner_status": "failed", "exit_code": 1}),
            ("no exit record", {}),
        ):
            with self.subTest(name):
                entry = self._assert_exit_settles_once("deny", exit_record, "failed")
                # The denial did not end this process, so it is not the reason recorded.
                self.assertNotIn("denied", entry["message"])
                self.assertNotIn("approval_id", entry)

    def test_live_worker_without_execution_authority_is_stopped_after_either_decision(self) -> None:
        for decision in ("allow", "deny"):
            with (
                self.subTest(decision),
                mock.patch.object(supervisor, "terminate_worker_pid") as terminate,
                mock.patch.object(supervisor, "preserve_dead_worker_worktree") as preserve,
            ):
                state, entries, resume = self._poll_approval(
                    decision,
                    self._parked_worker(deferred_tool_use=None),
                    pid_alive=True,
                    later_status_doc=self.MOVED_STATUS,
                    assignment_matches=None,
                )
                resume.assert_not_called()
                terminate.assert_called_once_with(999999)
                preserve.assert_called_once()
                self.assertEqual(preserve.call_args.kwargs["trigger"], "worker_superseded:execution_authority")
                self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "completed")
                self.assertEqual([entry["type"] for entry in entries], ["worker_superseded"])

    def _assert_decision_waits_for_exit(
        self, worker: dict, *, terminations: int, exit_record: dict | None = None
    ) -> None:
        """Poll a closing worker whose approval was decided before its first poll."""
        for decision, settled in (("allow", ("running", 1)), ("deny", ("failed", 0))):
            with (
                self.subTest(decision),
                mock.patch.object(supervisor, "terminate_worker_pid") as terminate,
            ):
                state = None
                for _poll in range(2):
                    state, entries, resume = self._poll_approval(
                        decision, self._leased(worker), state=state, pid_alive=True
                    )
                    resume.assert_not_called()
                    # A runner that reported failure keeps its lease but no longer renews it.
                    self._assert_original_keeps_its_slot(
                        state, "waiting_approval", renewed=worker.get("runner_status") != "failed"
                    )
                    self.assertFalse({entry["type"] for entry in entries} & {"worker_resumed", "worker_failed"})
                self.assertEqual(terminate.call_count, terminations)

                state["workers"]["run-1"].update(exit_record or {})
                state, _entries, resume = self._poll_approval(decision, state=state, pid_alive=False)
                self.assertEqual((state["workers"]["run-1"]["status"], resume.call_count), settled)

                # Later polls neither use the decision again nor settle it twice.
                if decision == "allow":
                    self.assertEqual(resume.call_args.args[1]["run_id"], "run-1")
                    self.assertNotIn("lease_released_at", state["queue"]["events"]["evt-1"])
                    self._assert_resumed_session_keeps_running(state)
                for _poll in range(2):
                    state, entries, resume = self._poll_approval(decision, state=state, pid_alive=False)
                    resume.assert_not_called()
                    if decision == "deny":
                        self.assertNotIn("worker_failed", [entry["type"] for entry in entries])
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")

    def test_failed_runner_waits_for_its_process_to_exit_before_the_decision_settles(self) -> None:
        """A runner that reported failure cannot continue, but it is not gone yet either."""
        self._assert_decision_waits_for_exit(
            self._parked_worker(runner_status="failed", exit_code=1, deferred_tool_use=None), terminations=2
        )

    def test_deferred_session_waits_for_its_process_to_exit_before_the_decision_settles(self) -> None:
        """`tool_deferred` ended the turn: nothing in the closing process awaits the answer.

        Recording the decision while that process is still closing would spend the
        approval, and the session would never be resumed with it.
        """
        receipt = {
            "type": "result",
            "stop_reason": "tool_deferred",
            "session_id": "sess-1",
            "deferred_tool_use": {"id": "toolu-1", "name": "Bash", "input": {"command": "docker ps"}},
        }
        worker = self._worker(log_path=self._log("deferred", json.dumps(receipt) + "\n"))
        self._assert_decision_waits_for_exit(
            worker, terminations=0, exit_record={"runner_status": "completed", "exit_code": 0}
        )

    def test_exited_worker_is_resumed_once_after_approval(self) -> None:
        state, entries, resume = self._poll_approval("allow", self._parked_worker(), pid_alive=False)
        resume.assert_called_once()
        self.assertEqual([entry["type"] for entry in entries if entry["type"] == "worker_resumed"], ["worker_resumed"])
        for _poll in range(2):
            state, entries, resume = self._poll_approval("allow", state=state, pid_alive=True)
            resume.assert_not_called()
            self.assertEqual(state["workers"]["run-1"]["status"], "running")
            self.assertNotIn("worker_resumed", [entry["type"] for entry in entries])

    def _continue_live_worker(self, **overrides) -> dict:
        """Poll a worker that is alive when its allow lands and has not used it yet."""
        worker = self._parked_worker(deferred_tool_use=None, **overrides)
        state = None
        for _poll in range(2):
            state, _entries, resume = self._poll_approval("allow", worker, state=state, pid_alive=True)
            resume.assert_not_called()
            self.assertEqual(state["workers"]["run-1"]["status"], "running")
        return state

    def test_worker_that_exits_before_using_its_approval_is_resumed_once(self) -> None:
        exits = {
            "no exit record": {},
            "failed runner": {"runner_status": "failed", "exit_code": 1},
            "turn ended without progress": {"runner_status": "completed", "exit_code": 0},
            "stalled first": {"status": "stalled"},
        }
        for name, exit_record in exits.items():
            with self.subTest(name):
                state = self._continue_live_worker()
                state["workers"]["run-1"].update(exit_record)
                state, entries, resume = self._poll_approval("allow", state=state, pid_alive=False)
                resume.assert_called_once()
                self.assertEqual(resume.call_args.kwargs["approval"]["approval_id"], self.APPROVAL_ID)
                self.assertEqual(state["workers"]["run-1"]["last_approval_id"], self.APPROVAL_ID)
                self.assertNotIn("worker_failed", [entry["type"] for entry in entries])
                self.assertNotIn(state["queue"]["events"]["evt-1"]["status"], {"completed", "failed", "done"})

                self._assert_resumed_session_keeps_running(state)
                for _poll in range(2):
                    state, entries, resume = self._poll_approval("allow", state=state, pid_alive=False)
                    resume.assert_not_called()
                    # The resumed session's own exit is not a lost approval.
                    self.assertNotIn("Approval state disappeared", str(entries))
                self.assertEqual(state["workers"]["run-1"]["status"], "failed")

    def _assert_resumed_session_keeps_running(self, state: dict) -> None:
        """The exit of the process it replaced must not stop or fail the new one."""
        resumed_pid = state["workers"]["run-1"]["pid"]
        self.assertNotEqual(resumed_pid, 999999)
        for poll in (1, 2):
            with mock.patch.object(supervisor, "terminate_worker_pid") as terminate:
                state, entries, resume = self._poll_approval("allow", state=state, pid_alive=True)
            resume.assert_not_called()
            terminate.assert_not_called()
            tracked = state["workers"]["run-1"]
            self.assertEqual((tracked["status"], tracked["pid"]), ("running", resumed_pid), f"poll {poll}")
            self.assertNotIn("worker_failed", [entry["type"] for entry in entries])

    def test_failed_runner_still_exiting_keeps_its_unused_approval(self) -> None:
        """It went back to running with the allow, then its runner failed before the wrapper was gone."""
        for status in ("running", "stalled"):
            for used_at_exit in (False, True):
                with self.subTest(status, used_at_exit=used_at_exit):
                    state = self._continue_live_worker()
                    state["workers"]["run-1"].update(status=status, runner_status="failed", exit_code=1)
                    for poll in (1, 2):
                        with mock.patch.object(supervisor, "terminate_worker_pid") as terminate:
                            state, entries, resume = self._poll_approval("allow", state=state, pid_alive=True)
                        resume.assert_not_called()
                        terminate.assert_called_once_with(999999)
                        tracked = state["workers"]["run-1"]
                        self.assertEqual((tracked["status"], tracked["pid"]), ("suspended_approval", 999999), poll)
                        self.assertIsNone(tracked["last_approval_id"])
                        self.assertNotIn("worker_failed", [entry["type"] for entry in entries])
                        self.assertNotIn(
                            state["queue"]["events"]["evt-1"]["status"], {"queued", "completed", "failed", "done"}
                        )

                    state, _entries, resume = self._poll_approval(
                        "allow", state=state, pid_alive=False, used=used_at_exit
                    )
                    if used_at_exit:
                        resume.assert_not_called()
                        self.assertEqual(state["workers"]["run-1"]["status"], "failed")
                        self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
                    else:
                        resume.assert_called_once()
                        self._assert_resumed_session_keeps_running(state)

    def test_failed_runner_that_used_its_approval_is_settled_at_once(self) -> None:
        state = self._continue_live_worker()
        state["workers"]["run-1"].update(runner_status="failed", exit_code=1)
        with mock.patch.object(supervisor, "terminate_worker_pid"):
            state, _entries, resume = self._poll_approval("allow", state=state, pid_alive=True, used=True)
        resume.assert_not_called()
        self.assertEqual(state["workers"]["run-1"]["status"], "failed")

    def test_resumed_session_does_not_inherit_the_exit_marker_file(self) -> None:
        """Both processes publish to one marker path, and the new one takes a moment to publish."""
        marker = self.logs / "resumed-runner-status.json"
        exit_marker = {"status": "failed", "exit_code": -15, "signal": 15, "finished_at": "2026-12-24T00:00:00Z"}
        for recorded_on in ("worker", "metadata"):
            with self.subTest(recorded_on):
                state = self._continue_live_worker()
                marker.write_text(json.dumps(exit_marker), encoding="utf-8")
                path_field = {"runner_status_path": str(marker)}
                state["workers"]["run-1"].update(path_field if recorded_on == "worker" else {"metadata": path_field})
                state, _entries, resume = self._poll_approval("allow", state=state, pid_alive=False)
                resume.assert_called_once()
                self._assert_resumed_session_keeps_running(state)

                marker.write_text(json.dumps({"status": "running", "exit_code": None, "signal": None}), encoding="utf-8")
                self._assert_resumed_session_keeps_running(state)
                tracked = state["workers"]["run-1"]
                self.assertEqual(tracked["runner_status"], "running")
                self.assertFalse({"runner_finished_at", "runner_signal", "signal"} & set(tracked))

    def test_refused_resume_keeps_the_exit_record_of_its_runner(self) -> None:
        """Nothing replaced that process, so its exit is still this worker's own."""

        def refuse(_config, target, _report, *, approval):
            target["protected_resume_refused"] = "protected_paths drifted"
            return None

        worker = self._parked_worker(runner_status="failed", exit_code=1)
        state, _entries, _resume = self._poll_approval("allow", worker, resume=refuse, pid_alive=False)
        tracked = state["workers"]["run-1"]
        self.assertEqual((tracked["status"], tracked["runner_status"], tracked["exit_code"]), ("failed", "failed", 1))

    def test_worker_that_exits_without_execution_authority_keeps_no_claim_on_its_unused_approval(self) -> None:
        state, _entries, resume = self._poll_approval(
            "allow",
            state=self._continue_live_worker(),
            pid_alive=False,
            later_status_doc=self.MOVED_STATUS,
            assignment_matches=None,
        )
        resume.assert_not_called()
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")

    def test_finished_worker_is_not_resumed_for_an_unused_approval(self) -> None:
        """Its task already moved on, so its exit is settled as the completion it is."""
        state = self._continue_live_worker()
        state["workers"]["run-1"].update(runner_status="completed", exit_code=0)
        with mock.patch.object(supervisor, "successful_worker_exit_outcome", return_value="lifecycle_complete"):
            state, _entries, resume = self._poll_approval("allow", state=state, pid_alive=False)
        resume.assert_not_called()
        self.assertEqual(state["workers"]["run-1"]["status"], "completed")

    def test_used_approval_never_resumes_an_exited_worker(self) -> None:
        """Whichever poll sees the exit first, a spent approval settles as an ordinary exit."""
        for use in ("used", "used_during_poll"):
            for name, start in (
                ("exited while parked", None),
                ("exited while running", self._continue_live_worker),
            ):
                with self.subTest(name, use=use):
                    state = start() if start else None
                    parked = self._parked_worker(deferred_tool_use=None)
                    state, entries, resume = self._poll_approval(
                        "allow", parked, state=state, pid_alive=False, **{use: True}
                    )
                    resume.assert_not_called()
                    self.assertEqual(state["workers"]["run-1"]["status"], "failed")
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
                    self.assertNotIn("Approval state disappeared", str(entries))
                    state, _entries, resume = self._poll_approval("allow", state=state, pid_alive=False, used=True)
                    resume.assert_not_called()

    def test_exited_worker_without_execution_authority_is_not_resumed(self) -> None:
        state, _entries, resume = self._poll_approval(
            "allow",
            self._parked_worker(),
            pid_alive=False,
            later_status_doc=self.MOVED_STATUS,
            assignment_matches=None,
        )
        resume.assert_not_called()
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")

    def test_exited_worker_is_failed_once_after_denial(self) -> None:
        state = None
        failures = []
        for _poll in range(2):
            state, entries, resume = self._poll_approval("deny", self._parked_worker(), state=state, pid_alive=False)
            resume.assert_not_called()
            failures += [entry for entry in entries if entry["type"] == "worker_failed"]
        self.assertEqual(state["workers"]["run-1"]["status"], "failed")
        self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
        self.assertEqual(len(failures), 1)

    def test_refused_protected_resume_of_an_exited_runner_is_failed(self) -> None:
        """A protected session whose sandbox cannot be re-proven is never resumed bare."""

        def refuse(_config, target, _report, *, approval):
            target["protected_resume_refused"] = "protected_paths drifted"
            return None

        state, entries, resume = self._poll_approval("allow", self._parked_worker(), resume=refuse, pid_alive=False)
        resume.assert_called_once()
        self.assertNotIn("worker_resumed", [entry["type"] for entry in entries])
        self._assert_refused_resume_settled(state, entries)

    def test_refused_protected_resume_settles_only_after_original_runner_exits(self) -> None:
        """A refusal already on the record keeps a live runner and its slot tracked."""
        worker = self._parked_worker(
            last_approval_id=self.APPROVAL_ID, protected_resume_refused="protected_paths drifted"
        )
        state, entries, resume = self._poll_approval("allow", worker, pid_alive=True)
        resume.assert_not_called()
        tracked = state["workers"]["run-1"]
        self.assertEqual(tracked["status"], "waiting_approval")
        self.assertEqual(tracked["protected_resume_refused"], "protected_paths drifted")
        self.assertNotIn(state["queue"]["events"]["evt-1"]["status"], {"completed", "failed", "done"})
        self.assertFalse({entry["type"] for entry in entries} & {"worker_failed", "worker_resumed"})

        state, entries, resume = self._poll_approval("allow", state=state, pid_alive=False)
        resume.assert_not_called()
        self._assert_refused_resume_settled(state, entries)

    def _assert_refused_resume_settled(self, state: dict, entries: list[dict]) -> None:
        settled = state["workers"]["run-1"]
        self.assertEqual(settled["status"], "failed")
        self.assertNotIn("protected_resume_refused", settled)
        self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
        messages = [entry.get("message", "") for entry in entries]
        self.assertTrue(any("Protected resume refused" in message for message in messages), messages)

    def test_boot_path_has_no_retry_resume_or_preemption_branch(self) -> None:
        """Structural guard: the divergence above comes from these being absent."""
        import ast

        source = Path(supervisor.__file__).read_text(encoding="utf-8")
        for node in ast.parse(source).body:
            if getattr(node, "name", "") == "reconcile_runtime_on_boot":
                worker_half = ast.unparse(node).split("queue_records = state.setdefault")[0]
                break
        else:  # pragma: no cover - the function must exist
            self.fail("reconcile_runtime_on_boot not found")
        for absent in (
            "is_transient_worker_failure",
            "maybe_trigger_retry_or_fallback",
            "higher_priority_ready_task_exists",
            "worker_supports_approval_resume",
            "resume_claude_worker",
            # The local-handoff proof routes the steady-state poll only.
            "terminal_local_handoff",
            "local_handoff_verified",
        ):
            with self.subTest(branch=absent):
                # assertNotIn would dump the whole 258-line function into the
                # failure output; assertFalse keeps the message readable.
                self.assertFalse(
                    absent in worker_half,
                    f"boot settlement gained a `{absent}` branch. The outcomes pinned "
                    "above depend on its absence, so if that is intended they need to "
                    "change with it -- this is a decision, not a lint failure.",
                )


class ZeroExitProviderQuotaSettlementTests(unittest.TestCase):
    """Both settlement paths report a zero-exit provider quota banner as quota."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # The committed example roster, never this host's config.json, with every
        # coordination path moved off the checkout: the pause writer is not mocked.
        self.config = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        root = Path(self.tmp.name)
        self.config["paths"] = {
            key: str(root / Path(str(value)).name) for key, value in (self.config.get("paths") or {}).items()
        }
        self.config.setdefault("provider_guardrails", {})["generic_exit_reassign_after"] = 2
        for name in ("_STATE_PATH", "_LEGACY_STATE_PATH"):
            patcher = mock.patch.object(supervisor.model_rotation, name, root / "antigravity_model_cooldown.json")
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _task(*, status: str = "in_progress", next_step: str = "Implement packet") -> dict[str, Any]:
        return {
            "id": "ODP-POSTCONDITION-001",
            "status": status,
            "owner": "Antigravity4",
            "reviewer": "Codex6",
            "next": next_step,
            "depends_on": [],
        }

    @staticmethod
    def _worker(
        task: dict[str, Any],
        *,
        run_id: str = "antigravity4-postcondition-1",
        reason: str = "owned_in_progress_dispatch",
        agent_id: str = "antigravity4",
        dispatch_head: str = "a" * 40,
    ) -> dict[str, Any]:
        dispatch_task = {
            "id": task["id"],
            "status": task["status"],
            "owner": task["owner"],
            "reviewer": task["reviewer"],
            "next": task["next"],
            "head": dispatch_head,
        }
        return {
            "run_id": run_id,
            "task_id": task["id"],
            "provider": agent_id,
            "agent_id": agent_id,
            "status": "running",
            "queue_event_id": f"evt-{run_id}",
            "pid": 999999,
            "runner_status": "completed",
            "exit_code": 0,
            "last_event_at": "2026-07-31T15:00:00Z",
            "request_snapshot": {
                "reason": reason,
                "metadata": {
                    "logical_agent_id": agent_id,
                    "task": dispatch_task,
                },
            },
        }

    def _poll(self, state: dict[str, Any], task: dict[str, Any], *, current_head: str) -> bool:
        with (
            mock.patch.object(supervisor, "load_approval_state", return_value={"pending": [], "history": []}),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": [task]}),
            mock.patch.object(supervisor, "load_provider_report", return_value={}),
            mock.patch.object(supervisor, "pid_is_alive", return_value=False),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=current_head),
            mock.patch.object(supervisor, "detect_worker_failure", side_effect=AssertionError("zero-exit worker must use postcondition path")),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            return supervisor.poll_workers(self.config, state)

    def _pi_banner_worker(self, task: dict[str, Any], log_text: str) -> dict[str, Any]:
        # The committed example roster has no pi lane; add it as the live
        # config declares it so the run is matched to its Pi assignment.
        self.config.setdefault("providers", {})["pi"] = {
            "delivery_mode": "pi",
            "pi": {"cli": ".orchestrator/bin/pi", "llm_provider": "openai-codex"},
        }
        self.config.setdefault("agents", {})["pi"] = {
            "display_name": "Pi",
            "account_pool": "pi_chatgpt",
            "provider": "pi",
            "adapter": "pi",
        }
        self.config.setdefault("account_pools", {})["pi_chatgpt"] = {
            "state": "healthy",
            "max_concurrent": 1,
        }
        worker = self._worker(task, run_id="pi-usage-limit-1", agent_id="pi")
        handle = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8")
        with handle:
            handle.write(log_text)
        self.addCleanup(os.unlink, handle.name)
        worker["log_path"] = handle.name
        return worker

    def _run_quota_path(self, run: Any) -> bool:
        # The pause writer is deliberately NOT mocked: it has its own zero-exit
        # guard, and mocking it once hid that the pause was never written.
        with (
            mock.patch.object(supervisor, "worker_writers_are_alive", return_value=False),
            mock.patch.object(supervisor, "write_failure_evidence", return_value="evidence/pi.json"),
        ):
            return run()

    def _assert_pi_quota_paused(self, state: dict[str, Any], run_id: str) -> None:
        pause = state["provider_guardrails"]["dispatch_pauses"]["pi"]
        self.assertEqual(pause["pause_kind"], "quota_terminal")
        self.assertEqual(pause["worker_run_id"], run_id)
        self.assertTrue(supervisor.provider_dispatch_paused(self.config, state, "pi"))
        pool = state["account_pool_runtime"]["pi_chatgpt"]
        self.assertEqual(pool["state"], "cooldown")
        self.assertEqual(pool["effective_concurrency"], 0)
        self.assertEqual(pool["failure_kind"], "quota_terminal")
        self.assertEqual(pool["last_worker_run_id"], run_id)
        self.assertEqual(pool["next_probe_at"], pause["blocked_until"])

    def _boot(self, state: dict[str, Any], task: dict[str, Any], *, current_head: str = "a" * 40) -> bool:
        with (
            mock.patch.object(supervisor, "load_status", return_value={"tasks": [task]}),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "pid_is_alive", return_value=False),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=current_head),
            mock.patch.object(supervisor, "write_activity_log"),
        ):
            return supervisor.reconcile_runtime_on_boot(self.config, state)

    def _cold_boot(self, state: dict[str, Any], task: dict[str, Any], *, current_head: str = "a" * 40) -> bool:
        """Use a fresh lifecycle module, never helpers left by an earlier poll."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("_cold_worker_lifecycle", THIS_DIR / "worker_lifecycle.py")
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        self.assertFalse(hasattr(fresh, "worker_dispatch_task_snapshot"))
        with mock.patch.object(supervisor, "worker_lifecycle", fresh):
            return self._boot(state, task, current_head=current_head)

    def _settle(self, path: str, state: dict[str, Any], task: dict[str, Any], *, head: str = "a" * 40) -> bool:
        if path == "boot":
            return self._run_quota_path(lambda: self._cold_boot(state, task, current_head=head))
        return self._run_quota_path(lambda: self._poll(state, task, current_head=head))

    def test_poll_zero_exit_pi_usage_limit_is_quota_not_no_progress(self) -> None:
        """pi prints its usage limit and exits 0; that is a quota failure."""
        task = self._task()
        task["owner"] = "Pi"
        worker = self._pi_banner_worker(task, "Codex error: The usage limit has been reached\n")
        streak_key = f"{task['id']}:pi"
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {}},
        }
        changed = self._run_quota_path(
            lambda: self._poll(state, task, current_head="a" * 40)
        )

        self.assertTrue(changed)
        self.assertEqual(worker["status"], "failed")
        self.assertNotEqual(worker["last_error"], supervisor.NO_PROGRESS_WORKER_EXIT_REASON)
        self.assertIn("usage limit has been reached", worker["last_error"])
        self._assert_pi_quota_paused(state, worker["run_id"])
        # A provider quota outage is environmental: it must not count toward the
        # task's own failure streak the way a no-progress exit does.
        receipt = state["provider_guardrails"]["task_failure_streaks"][streak_key]
        self.assertEqual(receipt["failure_id"], worker["run_id"])
        self.assertEqual(receipt.get("count", 0), 0)

    def _poll_stalled_unfinished_pi_run(self, log_text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Settle a pi run that went quiet, then exited 0 with its card unfinished."""
        task = self._task()
        task["owner"] = "Pi"
        worker = self._pi_banner_worker(task, log_text)
        worker["status"] = "stalled"
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {}},
        }
        self._run_quota_path(lambda: self._poll(state, task, current_head="a" * 40))
        self.assertEqual(worker["status"], "failed")
        return worker, state

    def test_poll_stalled_zero_exit_pi_usage_limit_pauses_provider(self) -> None:
        worker, state = self._poll_stalled_unfinished_pi_run("Codex error: The usage limit has been reached\n")
        self._assert_pi_quota_paused(state, worker["run_id"])

    def test_poll_stalled_zero_exit_without_banner_is_reaped_as_before(self) -> None:
        worker, state = self._poll_stalled_unfinished_pi_run("Error: quota exceeded in fixture output\nfinished\n")
        self.assertIn("no durable task progress", worker["last_error"])
        self.assertFalse(state["provider_guardrails"].get("dispatch_pauses"))
        self.assertFalse(state.get("account_pool_runtime"))

    def test_poll_zero_exit_without_banner_stays_no_progress(self) -> None:
        task = self._task()
        task["owner"] = "Pi"
        worker = self._pi_banner_worker(task, "Error: quota exceeded in fixture output\nfinished\n")
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {}},
        }
        changed = self._run_quota_path(
            lambda: self._poll(state, task, current_head="a" * 40)
        )

        self.assertTrue(changed)
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(worker["last_error"], supervisor.NO_PROGRESS_WORKER_EXIT_REASON)
        self.assertFalse(state["provider_guardrails"].get("dispatch_pauses"))
        self.assertFalse(state.get("account_pool_runtime"))

    # What each CLI really prints when its account is out of quota.
    FINALIZE_QUOTA_BANNERS = {
        "claude": "You've hit your session limit \u00b7 resets 5pm (UTC)",
        "pi": "Codex error: The usage limit has been reached",
        "antigravity": (
            "Error: Individual quota reached. Please upgrade your subscription to "
            "increase your limits. Resets in 2h21m32s."
        ),
    }

    def _finalize_run(
        self,
        provider: str,
        log_text: str,
        *,
        dispatched_status: str = "review_approved",
        worker_status: str = "running",
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """A finalize run of `provider` that exited 0 and left `log_text` behind.

        `worker_status` is what the last poll called it: `stalled` when it had
        gone quiet before it exited, which settles in its own branch.
        """
        task = {
            **self._task(status="review_approved", next_step="PR merged"),
            "owner": provider.capitalize(),
            "approved_head": "a" * 40,
            "pr_url": "https://example.invalid/pull/1",
            "artifacts": ["docs/a.md"],
            "acceptance": ["recorded"],
        }
        worker = self._pi_banner_worker(task, log_text)
        worker.update(provider=provider, agent_id=provider, status=worker_status)
        request = worker["request_snapshot"]
        request["reason"] = "owned_finalize_dispatch"
        request["metadata"]["logical_agent_id"] = provider
        request["metadata"]["task"].update(
            status=dispatched_status, pr_url=task["pr_url"], artifacts=list(task["artifacts"])
        )
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {}},
        }
        return task, worker, state

    def _assert_finalize_banner_pauses(
        self, provider: str, *, worker_status: str = "running", path: str = "poll"
    ) -> None:
        banner = self.FINALIZE_QUOTA_BANNERS[provider]
        task, worker, state = self._finalize_run(provider, banner + "\n", worker_status=worker_status)
        if provider == "antigravity":
            # agy moves to its other model quota first; it pauses once both are out.
            supervisor.model_rotation.record_exhaustion(self.config, provider, 3600, pool="claude")
            worker["antigravity_model_pool"] = "gemini"
        before = copy.deepcopy(task)
        preserved_while: list[str] = []

        with mock.patch.object(
            supervisor,
            "preserve_dead_worker_worktree",
            side_effect=lambda _config, _state, dead, **_kwargs: preserved_while.append(dead["status"]),
        ):
            self.assertTrue(self._settle(path, state, task))
            stable_keys = ("workers", "queue", "provider_guardrails", "account_pool_runtime")
            settled = {key: copy.deepcopy(state.get(key)) for key in stable_keys}
            # A later tick/restart must not preserve or account for this exit twice.
            self._settle(path, state, task)
            self.assertEqual({key: state.get(key) for key in stable_keys}, settled)

        self.assertEqual(worker["status"], "failed", "a quota banner was settled as a normal finalize")
        self.assertIsNone(worker.get("progress_outcome"))
        # Uncommitted work is backed up once, before the run is settled.
        self.assertEqual(preserved_while, [worker_status])
        self.assertNotEqual(worker["last_error"], supervisor.NO_PROGRESS_WORKER_EXIT_REASON)
        self.assertEqual(state["queue"]["events"][worker["queue_event_id"]]["status"], "failed")
        pause = state["provider_guardrails"]["dispatch_pauses"][provider]
        self.assertEqual(pause["pause_kind"], "quota_terminal")
        self.assertEqual(pause["worker_run_id"], worker["run_id"])
        self.assertGreater(datetime.fromisoformat(pause["blocked_until"]), datetime.now(UTC))
        self.assertTrue(supervisor.provider_dispatch_paused(self.config, state, provider))
        pool = state["account_pool_runtime"][self.config["agents"][provider]["account_pool"]]
        self.assertEqual(pool["state"], "cooldown")
        self.assertEqual(pool["next_probe_at"], pause["blocked_until"])
        # The outage is the provider's: it neither counts against nor edits the card.
        streak = state["provider_guardrails"]["task_failure_streaks"][f"{task['id']}:{provider}"]
        self.assertEqual(streak.get("count", 0), 0)
        self.assertEqual(task, before)

    def test_poll_finalize_claude_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("claude")

    def test_poll_finalize_pi_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("pi")

    def test_poll_finalize_antigravity_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("antigravity")

    def test_poll_stalled_finalize_claude_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("claude", worker_status="stalled")

    def test_poll_stalled_finalize_pi_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("pi", worker_status="stalled")

    def test_poll_stalled_finalize_antigravity_quota_banner_pauses_provider(self) -> None:
        self._assert_finalize_banner_pauses("antigravity", worker_status="stalled")

    def _assert_only_spent_model_cools(self, path: str) -> None:
        """With its other model quota still open, agy rotates as for any quota failure."""
        for worker_status in ("running", "stalled"):
            with self.subTest(worker=worker_status):
                (Path(self.tmp.name) / "antigravity_model_cooldown.json").unlink(missing_ok=True)
                task, worker, state = self._finalize_run(
                    "antigravity", self.FINALIZE_QUOTA_BANNERS["antigravity"] + "\n", worker_status=worker_status
                )
                worker["antigravity_model_pool"] = "gemini"
                self._settle(path, state, task)

                self.assertEqual(worker["status"], "failed")
                self.assertFalse(state["provider_guardrails"].get("dispatch_pauses"))
                [cooldown] = supervisor.model_rotation.status("antigravity").values()
                self.assertGreater(
                    datetime.fromisoformat(cooldown["gemini_until"]), datetime.now(UTC) + timedelta(hours=2)
                )
                self.assertIsNone(cooldown.get("claude_until"))

    def test_poll_finalize_antigravity_quota_banner_cools_only_the_spent_model_quota(self) -> None:
        self._assert_only_spent_model_cools("poll")

    def test_boot_finalize_antigravity_quota_banner_cools_only_the_spent_model_quota(self) -> None:
        self._assert_only_spent_model_cools("boot")

    def _assert_finalize_settles_normally(
        self,
        task: dict[str, Any],
        worker: dict[str, Any],
        state: dict[str, Any],
        *,
        head: str = "a" * 40,
        path: str = "poll",
    ) -> None:
        self._settle(path, state, task, head=head)
        self.assertEqual(worker["status"], "completed")
        self.assertEqual(worker["progress_outcome"], "lifecycle_complete")
        self.assertEqual(state["queue"]["events"][worker["queue_event_id"]]["status"], "completed")
        self.assertFalse(state["provider_guardrails"].get("dispatch_pauses"))
        self.assertFalse(state.get("account_pool_runtime"))

    def test_boot_finalize_quota_banner_pauses_like_the_poll(self) -> None:
        """Boot-only matrix, also runnable in a process before any poll.

        The six poll cases above use exactly the same outcome assertions.
        """
        for provider, worker_status in itertools.product(self.FINALIZE_QUOTA_BANNERS, ("running", "stalled")):
            with self.subTest(provider=provider, worker=worker_status):
                (Path(self.tmp.name) / "antigravity_model_cooldown.json").unlink(missing_ok=True)
                self._assert_finalize_banner_pauses(provider, worker_status=worker_status, path="boot")

    def test_boot_run_that_advanced_its_card_completes_despite_a_banner(self) -> None:
        cases = (
            ("review", "review_approved", "a" * 40),
            ("in_progress", "review_approved", "a" * 40),
            ("in_progress", "done", "a" * 40),
            ("review_approved", "done", "a" * 40),
            ("review_approved", "review_approved", "b" * 40),
        )
        for (provider, banner), worker_status, (dispatched, current, head) in itertools.product(
            self.FINALIZE_QUOTA_BANNERS.items(), ("running", "stalled"), cases
        ):
            with self.subTest(
                provider=provider, worker=worker_status, dispatched=dispatched, current=current, head=head[0]
            ):
                task, worker, state = self._finalize_run(
                    provider, banner + "\n", dispatched_status=dispatched, worker_status=worker_status
                )
                task["status"] = current
                self._assert_finalize_settles_normally(task, worker, state, head=head, path="boot")

    def test_boot_finalize_without_its_own_banner_never_pauses(self) -> None:
        logs = {
            "no banner": "PR is still open; card left at review_approved.\n",
            "generic wording": "Error: quota exceeded in fixture output\nfinished\n",
            "generic prose": "The note says the usage limit has been reached and 429 rate limit was seen.\n",
            "quoted banner": "AssertionError: expected You've hit your session limit banner to be hidden\n",
            "quoted full banner": "",
        }
        for provider, worker_status, (name, log_text) in itertools.product(
            self.FINALIZE_QUOTA_BANNERS, ("running", "stalled"), logs.items()
        ):
            with self.subTest(provider=provider, worker=worker_status, log=name):
                if name == "quoted full banner":
                    log_text = f"AssertionError: expected {self.FINALIZE_QUOTA_BANNERS[provider]} banner to be hidden\n"
                self._assert_finalize_settles_normally(
                    *self._finalize_run(provider, log_text, worker_status=worker_status), path="boot"
                )

    def test_boot_finalize_without_a_dispatch_snapshot_settles_normally(self) -> None:
        for provider, worker_status in itertools.product(self.FINALIZE_QUOTA_BANNERS, ("running", "stalled")):
            with self.subTest(provider=provider, worker=worker_status):
                task, worker, state = self._finalize_run(
                    provider, self.FINALIZE_QUOTA_BANNERS[provider] + "\n", worker_status=worker_status
                )
                del worker["request_snapshot"]["metadata"]["task"]
                self._assert_finalize_settles_normally(task, worker, state, path="boot")

    def test_poll_run_that_advanced_its_card_completes_despite_a_banner(self) -> None:
        cases = (
            ("review", "review_approved", "a" * 40),
            ("in_progress", "review_approved", "a" * 40),
            ("in_progress", "done", "a" * 40),
            ("review_approved", "done", "a" * 40),
            # Still approved, but not the version this run was sent to close.
            ("review_approved", "review_approved", "b" * 40),
        )
        for (provider, banner), worker_status, (dispatched, current, head) in itertools.product(
            self.FINALIZE_QUOTA_BANNERS.items(), ("running", "stalled"), cases
        ):
            with self.subTest(
                provider=provider, worker=worker_status, dispatched=dispatched, current=current, head=head[0]
            ):
                task, worker, state = self._finalize_run(
                    provider, banner + "\n", dispatched_status=dispatched, worker_status=worker_status
                )
                task["status"] = current
                self._assert_finalize_settles_normally(task, worker, state, head=head)

    def test_poll_finalize_without_its_own_banner_never_pauses(self) -> None:
        logs = {
            "no banner": "PR is still open; card left at review_approved.\n",
            "generic wording": "Error: quota exceeded in fixture output\nfinished\n",
            "generic prose": "The note says the usage limit has been reached and 429 rate limit was seen.\n",
            "quoted banner": "AssertionError: expected You've hit your session limit banner to be hidden\n",
            "quoted full banner": "",
        }
        for provider, worker_status, (name, log_text) in itertools.product(
            self.FINALIZE_QUOTA_BANNERS, ("running", "stalled"), logs.items()
        ):
            with self.subTest(provider=provider, worker=worker_status, log=name):
                if name == "quoted full banner":
                    log_text = f"AssertionError: expected {self.FINALIZE_QUOTA_BANNERS[provider]} banner to be hidden\n"
                self._assert_finalize_settles_normally(
                    *self._finalize_run(provider, log_text, worker_status=worker_status)
                )

    def test_poll_finalize_without_a_dispatch_snapshot_settles_normally(self) -> None:
        """No snapshot means no proof that the run left its card unchanged."""
        for provider, worker_status in itertools.product(self.FINALIZE_QUOTA_BANNERS, ("running", "stalled")):
            with self.subTest(provider=provider, worker=worker_status):
                task, worker, state = self._finalize_run(
                    provider, self.FINALIZE_QUOTA_BANNERS[provider] + "\n", worker_status=worker_status
                )
                del worker["request_snapshot"]["metadata"]["task"]
                self._assert_finalize_settles_normally(task, worker, state)

    def test_boot_reconciliation_zero_exit_pi_usage_limit_is_quota_not_no_progress(self) -> None:
        task = self._task()
        task["owner"] = "Pi"
        worker = self._pi_banner_worker(task, "Codex error: The usage limit has been reached\n")
        streak_key = f"{task['id']}:pi"
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {streak_key: {"count": 1}}},
        }

        changed = self._run_quota_path(lambda: self._boot(state, task))

        self.assertTrue(changed)
        self.assertEqual(worker["status"], "failed")
        self.assertNotEqual(worker["last_error"], supervisor.NO_PROGRESS_WORKER_EXIT_REASON)
        self.assertIn("usage limit has been reached", worker["last_error"])
        self._assert_pi_quota_paused(state, worker["run_id"])
        self.assertEqual(state["provider_guardrails"]["task_failure_streaks"][streak_key]["count"], 1)

    def test_boot_reconciliation_zero_exit_without_banner_never_pauses(self) -> None:
        task = self._task()
        task["owner"] = "Pi"
        worker = self._pi_banner_worker(task, "Error: quota exceeded in fixture output\nfinished\n")
        state = {
            "queue": {"events": {worker["queue_event_id"]: {"status": "started"}}},
            "workers": {worker["run_id"]: worker},
            "provider_guardrails": {"task_failure_streaks": {}},
        }
        changed = self._run_quota_path(lambda: self._boot(state, task))

        self.assertTrue(changed)
        self.assertEqual(worker["status"], "failed")
        self.assertFalse(state["provider_guardrails"].get("dispatch_pauses"))
        self.assertFalse(state.get("account_pool_runtime"))
        self.assertEqual(
            state["provider_guardrails"]["task_failure_streaks"][f"{task['id']}:pi"]["count"], 1
        )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class OwnerReviewHandoffReturnTests(unittest.TestCase):
    """An owner that submits, keeps editing and exits gets its own work back once.

    The first occurrence was ODP-SITESCORE-GATE2-REPORT-261227 (PR #2190): the
    owner submitted, asked for re-review, went on editing past the supersede
    grace and was stopped. The poll recorded the dirt, called the run superseded
    and left the card in review, so every reviewer lease was refused.

    Real Git checkout, real board file, real seal and real lease gate; only the
    dashboard sync behind the board write and the provider processes are stubbed.
    """

    TASK_ID = "T-RETURN-1"
    BRANCH = f"task/{TASK_ID}"
    SUBMITTED = "submitted = True\n"
    UNSUBMITTED = "submitted = True\nlate_edit = True\n"

    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.git_root = Path(tmp.name).resolve()
        origin, cls.repo = cls.git_root / "origin.git", cls.git_root / "repo"
        cls.tree = cls.git_root / "worktrees" / "pantheon" / cls.TASK_ID.lower()
        _git(cls.git_root, "init", "--quiet", "--bare", str(origin))
        _git(cls.git_root, "init", "--quiet", "-b", "dev", str(cls.repo))
        with (cls.repo / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("[user]\n\temail = test@example.invalid\n\tname = Test\n")
            config.write(f'[remote "origin"]\n\turl = {origin}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
        (cls.repo / "README.md").write_text("base\n", encoding="utf-8")
        cls._commit(cls.repo, "base")
        cls.base = _git(cls.repo, "rev-parse", "HEAD")
        _git(cls.repo, "worktree", "add", "--quiet", "-b", cls.BRANCH, str(cls.tree), "dev")
        (cls.tree / "work.py").write_text(cls.SUBMITTED, encoding="utf-8")
        cls._commit(cls.tree, "submitted work")
        cls.head = _git(cls.tree, "rev-parse", "HEAD")
        _git(cls.repo, "push", "--quiet", "origin", "dev", cls.BRANCH)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Every test starts from the submitted, clean checkout.
        (self.tree / "work.py").write_text(self.SUBMITTED, encoding="utf-8")
        (self.tree / "new_case.py").unlink(missing_ok=True)

        self.board = self.root / "ai-status.json"
        self.config = {
            "paths": {
                name: str(self.root / file)
                for name, file in {
                    "status_file": "ai-status.json",
                    "state_file": "runtime-state.json",
                    "activity_log": "activity.jsonl",
                    "event_queue": "event-queue.jsonl",
                    "approval_queue": "approval-queue.json",
                }.items()
            },
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "coordination": {
                "repositories": {
                    "pantheon": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"}
                }
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "worker_worktrees": {"root": str(self.git_root / "worktrees")},
            "worker_runtime": {"supersede_grace_seconds": 120},
            "providers": {"claude": {"delivery_mode": "claude_cli"}, "codex": {"delivery_mode": "codex"}},
            "agents": {
                "claude": {"display_name": "Claude", "provider": "claude", "account_pool": "claude_main"},
                "codex": {"display_name": "Codex", "provider": "codex", "account_pool": "codex_main"},
            },
            "account_pools": {"claude_main": {"max_concurrent": 2}, "codex_main": {"max_concurrent": 2}},
        }
        self._approvals([])
        self.task = {
            "id": self.TASK_ID,
            "title": "Return unsealed work",
            "owner": "Claude",
            "reviewer": "Codex",
            "status": "review",
            "depends_on": [],
            "artifacts": ["work.py"],
            "next": "Independent review required",
            "pr_number": 2190,
            "pr_url": "https://example.invalid/pull/2190",
            "review_submission": {
                "pr_number": 2190,
                "branch": self.BRANCH,
                "base_branch": "dev",
                "remote_sha": self.head,
                "verified_at": self._ago(300),
                "submitted_by": "Claude",
            },
        }
        self._write_board()

        for target, value in (
            ("sync_status_pipeline", True),
            ("console_log", None),
            ("load_provider_report", {}),
            ("higher_priority_ready_task_exists", False),
        ):
            patcher = mock.patch.object(supervisor, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- fixture ---------------------------------------------------------

    @staticmethod
    def _ago(seconds: int) -> str:
        return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _commit(cwd: Path, message: str) -> None:
        _git(cwd, "add", "-A")
        _git(cwd, "commit", "--quiet", "-m", message)

    def _write_board(self, **changes) -> None:
        """What another canonical writer leaves on the board, with its re-review handoff."""
        self.task.update(changes)
        handoff = {"task_id": self.TASK_ID, "from": "Claude", "to": "Codex", "message": "re-review", "status": "pending"}
        self.board.write_text(
            json.dumps({"tasks": [self.task], "handoffs": [handoff], "blockers": []}), encoding="utf-8"
        )

    def _approvals(self, pending: list[dict]) -> None:
        (self.root / "approval-queue.json").write_text(
            json.dumps({"version": 2, "pending": pending, "history": []}), encoding="utf-8"
        )

    def _card(self) -> dict:
        return json.loads(self.board.read_text(encoding="utf-8"))["tasks"][0]

    def _handoffs(self) -> list[str]:
        return [item["status"] for item in json.loads(self.board.read_text(encoding="utf-8"))["handoffs"]]

    def _activity(self, kind: str) -> list[dict]:
        path = self.root / "activity.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [entry for entry in map(json.loads, lines) if entry.get("type") == kind]

    def _run(self, **overrides) -> dict:
        run = {
            "run_id": "run-1",
            "status": "running",
            "task_id": self.TASK_ID,
            "provider": "claude",
            "agent_id": "claude",
            "logical_agent_id": "claude",
            "queue_event_id": "evt-1",
            "pid": None,
            "started_at": self._ago(3600),
            "runner_status": "failed",
            "exit_code": 143,
            "runner_signal": 15,
            "workspace_mode": "isolated_worktree",
            "workspace_path": str(self.tree),
            "workspace_branch": self.BRANCH,
            "request_snapshot": {
                "reason": "owned_in_progress_dispatch",
                "metadata": {
                    "task": {"id": self.TASK_ID, "status": "in_progress", "owner": "claude", "reviewer": "codex"}
                },
            },
        }
        run.update(overrides)
        return run

    def _state(self, run: dict) -> dict:
        return {
            "workers": {run["run_id"]: run},
            "queue": {
                "events": {"evt-1": {"status": "started", "run_id": run["run_id"], "lease_owner": run["run_id"]}}
            },
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
            "worker_worktrees": {"leases": {}, "handoff_blocks": {}},
        }

    def _late_writer(self) -> subprocess.Popen:
        """An owner process mid-edit that writes its last bytes only after being told to stop."""
        ready = self.root / "ready"
        ready.unlink(missing_ok=True)
        writer = subprocess.Popen(
            [
                sys.executable, "-c",
                "import pathlib, signal, sys, time\n"
                "tree, ready = map(pathlib.Path, sys.argv[1:3])\n"
                "def stop(*_):\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(0.3)\n"
                "    (tree / 'work.py').write_text(sys.argv[3]); (tree / 'new_case.py').write_text('case = 1\\n')\n"
                "    sys.exit(143)\n"
                "signal.signal(signal.SIGTERM, stop); (tree / 'work.py').write_text('half an edit\\n'); ready.touch()\n"
                "time.sleep(60)\n",
                str(self.tree), str(ready), self.UNSUBMITTED,
            ],
            cwd=self.tree,
            start_new_session=True,
        )
        self.addCleanup(lambda: (writer.poll() is None and writer.kill(), writer.wait()))
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists())
        return writer

    def _wait_for_exit(self, writer: subprocess.Popen) -> None:
        deadline = time.monotonic() + 20
        while supervisor.pid_is_alive(writer.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(supervisor.pid_is_alive(writer.pid), "the writer was never told to stop")

    def _leave_unsubmitted_work(self) -> None:
        (self.tree / "work.py").write_text(self.UNSUBMITTED, encoding="utf-8")
        (self.tree / "new_case.py").write_text("case = 1\n", encoding="utf-8")

    def _assert_work_intact(self) -> None:
        self.assertEqual(_git(self.tree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(_git(self.tree, "symbolic-ref", "--short", "HEAD"), self.BRANCH)
        self.assertEqual((self.tree / "work.py").read_text(encoding="utf-8"), self.UNSUBMITTED)
        self.assertEqual((self.tree / "new_case.py").read_text(encoding="utf-8"), "case = 1\n")

    def _lease(self, state: dict, agent: str, reason: str) -> tuple[bool, str | None]:
        """Ask the real lease gate for the task's checkout on this agent's behalf."""
        request = supervisor.DeliveryRequest(
            agent_id=agent.lower(),
            provider=agent.lower(),
            delivery_mode="test",
            message="go",
            task_id=self.TASK_ID,
            reason=reason,
            metadata={"task": self._card()},
        )
        with mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]):
            return supervisor.prepare_worker_workspace(
                self.config, state, request, queue_event_id="evt-next", target_agent=agent
            )

    def _reviewer_lease(self, state: dict) -> tuple[bool, str | None]:
        return self._lease(state, "Codex", "review_ready_dispatch")

    def _owner_lease(self, state: dict) -> tuple[bool, str | None]:
        return self._lease(state, "Claude", "owned_in_progress_dispatch")

    def _assert_returned_once(self, state: dict, run_id: str = "run-1") -> None:
        card = self._card()
        self.assertEqual((card["status"], card["owner"], card["reviewer"]), ("in_progress", "Claude", "Codex"))
        # The PR and what was submitted stay; only the reviewer's turn is withdrawn.
        for field in ("review_submission", "pr_number", "pr_url"):
            self.assertEqual(card[field], self.task[field])
        self.assertEqual(self._handoffs(), ["done"])
        self.assertEqual(card["handoff_seal"]["worker_run_id"], run_id)
        run = state["workers"][run_id]
        self.assertEqual((run["status"], run["progress_outcome"]), ("failed", "handoff_seal_rejected"))
        self.assertEqual(len(self._activity("worker_handoff_seal_rejected")), 1)
        self.assertEqual(len(self._activity("worker_handoff_rejected")), 1)
        streak = state["provider_guardrails"]["task_failure_streaks"][f"{self.TASK_ID}:claude"]
        self.assertEqual((streak["failure_id"], streak["count"]), (run_id, 1))
        self._assert_work_intact()

    def _assert_kept_in_review(self, state: dict, board: str, *, try_lease: bool = True) -> None:
        self.assertEqual(self.board.read_text(encoding="utf-8"), board, "the board must not move without proof")
        self.assertEqual(self._activity("worker_handoff_seal_rejected"), [])
        if try_lease:
            self.assertFalse(self._reviewer_lease(state)[0], "a reviewer must never get the owner's unsubmitted work")
        self._assert_work_intact()

    def _superseded_by_an_older_poll(self) -> tuple[dict, dict]:
        """What the runtime before this fix left: a seal, a superseded run, a card in review."""
        self._leave_unsubmitted_work()
        run = self._run(status="superseded")
        state = self._state(run)
        self.assertTrue(
            supervisor.preserve_dead_worker_worktree(
                self.config, state, run, task=self._card(), trigger="worker_superseded:assignment_moved"
            )
        )
        state["queue"]["events"]["evt-1"]["status"] = "completed"
        return state, run

    # -- the exit itself -------------------------------------------------

    def test_every_way_an_owner_exits_returns_its_unsealed_review_the_same_way(self) -> None:
        exits = {
            "stopped by a signal": {},
            "crashed": {"exit_code": 1, "runner_signal": None},
            "vanished without a marker": {"runner_status": None, "exit_code": None, "runner_signal": None},
            "clean exit": {"runner_status": "completed", "exit_code": 0, "runner_signal": None},
            "went quiet, then exited": {
                "status": "stalled", "runner_status": "completed", "exit_code": 0, "runner_signal": None,
            },
        }
        outcomes = {}
        for name, fields in exits.items():
            with self.subTest(exit=name):
                self.setUp()
                self._leave_unsubmitted_work()
                state = self._state(self._run(**fields))
                supervisor.poll_workers(self.config, state)
                self._assert_returned_once(state)
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
                block = state["worker_worktrees"]["handoff_blocks"][self.TASK_ID]
                outcomes[name] = (block["reason"], block["owner"], block["rejection_count"], self._card()["handoff_seal"]["reason"])

                # Later polls, and a restart that reloads the saved state, add nothing.
                board = self.board.read_text(encoding="utf-8")
                for later in (state, json.loads(json.dumps(state))) if name == "clean exit" else ():
                    supervisor.poll_workers(self.config, later)
                    self.assertEqual(self.board.read_text(encoding="utf-8"), board)
                    self._assert_returned_once(later)
        self.assertEqual(set(outcomes.values()), {("owner_dirty", "Claude", 1, "owner_dirty")})

    def test_owner_still_editing_after_the_grace_is_stopped_before_it_is_sealed(self) -> None:
        """The live sequence: the last bytes written on the way out must be in the seal."""
        writer = self._late_writer()
        run = self._run(
            pid=writer.pid, runner_status="running", exit_code=None, runner_signal=None,
            last_heartbeat_at=self._ago(0),
        )
        state = self._state(run)

        # Within the grace the owner keeps running.
        supervisor.poll_workers(self.config, state)
        self.assertEqual((run["status"], self._card()["status"]), ("running", "review"))
        self.assertIsNone(writer.poll())

        # Past it the owner is stopped. Nothing is sealed or handed over while it still writes.
        run["supersede_deferred_since"] = self._ago(600)
        supervisor.poll_workers(self.config, state)
        self.assertEqual((run["status"], self._card()["status"]), ("running", "review"))
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"], {})
        self.assertFalse(self._reviewer_lease(state)[0])

        self._wait_for_exit(writer)
        run.update(runner_status="failed", exit_code=143, runner_signal=15)
        supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)
        self.assertTrue(self._owner_lease(state)[0], "the seal must match the bytes the owner left")

    def test_nothing_is_sealed_while_any_writer_of_a_gone_owner_lives(self) -> None:
        """The wrapper is gone or going; its CLI or a descendant still writes the checkout."""
        closed_early = {"status": "failed", "last_error": "Worker exited."}
        cases = {
            "wrapper lingers after its failed marker": (lambda writer: {"pid": writer.pid}, "running", "review"),
            "CLI outlives the wrapper": (lambda writer: {"child_pid": writer.pid}, "running", "review"),
            "descendant known only by its checkout": (lambda writer: {}, "running", "review"),
            "went quiet": (lambda writer: {"status": "stalled", "child_pid": writer.pid}, "stalled", "review"),
            "CLI submits after the wrapper died": (lambda writer: {"child_pid": writer.pid}, "running", "in_progress"),
            "failed before its event settled": (lambda writer: {**closed_early, "child_pid": writer.pid}, "failed", "review"),
        }
        for name, (fields, held_as, card_status) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                self._write_board(status=card_status)
                writer = self._late_writer()
                run = self._run(**fields(writer))
                state = self._state(run)
                self.assertTrue(supervisor.poll_workers(self.config, state))
                self.assertEqual((run["status"], self._card()["status"]), (held_as, card_status))
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "started")
                self.assertEqual(state["worker_worktrees"]["handoff_blocks"], {}, "half an edit must not be sealed")
                self.assertFalse(self._reviewer_lease(state)[0])

                self._wait_for_exit(writer)
                self._write_board(status="review")
                supervisor.poll_workers(self.config, state)
                if held_as == "failed":
                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
                self._assert_returned_once(state)
                self.assertEqual(len(self._activity("worker_exit_waits_for_writers")), 1)
                self.assertTrue(self._owner_lease(state)[0], "the seal must match the bytes the owner left")

    def test_quota_exit_is_fenced_at_once_and_still_answers_for_a_late_submission(self) -> None:
        self._write_board(status="in_progress")
        writer = self._late_writer()
        run = self._run(child_pid=writer.pid, exit_code=1, runner_signal=None)
        state = self._state(run)
        with mock.patch.object(supervisor, "detect_worker_failure", return_value="ERROR: You've hit your usage limit."):
            supervisor.poll_workers(self.config, state)
        self.assertTrue(run["pending_fence"], "an exhausted account must not wait for its writers")
        self.assertEqual(run["status"], "running")

        self._wait_for_exit(writer)
        self._write_board(status="review")
        for _ in range(3):
            supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)
        self.assertTrue(self._owner_lease(state)[0], "the seal must match the bytes the owner left")

    def test_writers_of_another_live_run_are_never_stopped(self) -> None:
        writer = self._late_writer()
        state = self._state(self._run())
        state["workers"]["run-2"] = self._run(run_id="run-2", queue_event_id="evt-2", child_pid=writer.pid, status="fallback")
        with mock.patch.object(supervisor, "terminate_worker_writers") as stop:
            supervisor.poll_workers(self.config, state)
        stop.assert_not_called()
        self.assertEqual(state["workers"]["run-1"]["status"], "running")
        self.assertEqual(self._card()["status"], "review")

    def _poll_with_a_board_read_before_the_submission(self, state: dict) -> None:
        """The poll reads the card in progress; the run submits and exits before the poll reaches it."""
        read = supervisor.load_status
        stale = [{"tasks": [{**self.task, "status": "in_progress"}], "handoffs": [], "blockers": []}]
        with mock.patch.object(supervisor, "load_status", side_effect=lambda config: stale.pop() if stale else read(config)):
            supervisor.poll_workers(self.config, state)
        self.assertEqual(stale, [])

    def test_submission_made_after_the_poll_read_the_board_is_settled_as_a_review(self) -> None:
        clean = {"runner_status": "completed", "exit_code": 0, "runner_signal": None}
        for name, fields in (("clean exit", clean), ("stopped", {}), ("went quiet", {**clean, "status": "stalled"})):
            with self.subTest(exit=name):
                self.setUp()
                self._leave_unsubmitted_work()
                state = self._state(self._run(**fields))
                self._poll_with_a_board_read_before_the_submission(state)
                self._assert_returned_once(state)
                supervisor.poll_workers(self.config, state)
                self._assert_returned_once(state)
        with self.subTest(exit="nothing left behind"):
            self.setUp()
            board = self.board.read_text(encoding="utf-8")
            state = self._state(self._run(**clean))
            self._poll_with_a_board_read_before_the_submission(state)
            self.assertEqual(state["workers"]["run-1"]["status"], "completed")
            self.assertEqual(self.board.read_text(encoding="utf-8"), board)
            leased, message = self._reviewer_lease(state)
            self.assertTrue(leased, message)

    def test_owner_whose_lease_expired_in_review_is_stopped_and_sealed_too(self) -> None:
        self._leave_unsubmitted_work()
        run = self._run(
            pid=424242, runner_status="running", exit_code=None, runner_signal=None,
            last_heartbeat_at=self._ago(7200), lease_expires_at=self._ago(3600),
        )
        state = self._state(run)
        with (
            mock.patch.object(supervisor, "pid_is_alive", side_effect=lambda pid: pid == 424242),
            mock.patch.object(supervisor, "terminate_worker_writers") as stop,
        ):
            supervisor.poll_workers(self.config, state)
        stop.assert_called_once_with(run)
        self.assertEqual((run["status"], self._card()["status"]), ("running", "review"))
        with mock.patch.object(supervisor, "pid_is_alive", return_value=False):
            supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)

    def test_commit_made_after_the_submission_is_returned_unless_it_left_that_candidate(self) -> None:
        self.addCleanup(_git, self.tree, "reset", "--quiet", "--hard", self.head)
        (self.tree / "work.py").write_text(self.UNSUBMITTED, encoding="utf-8")
        self._commit(self.tree, "committed but never submitted")
        later = _git(self.tree, "rev-parse", "HEAD")
        state = self._state(self._run())
        supervisor.poll_workers(self.config, state)
        self.assertEqual(self._card()["status"], "in_progress")
        self.assertEqual(self._card()["handoff_seal"]["reason"], "review_head_mismatch")
        self.assertEqual(_git(self.tree, "rev-parse", "HEAD"), later)

        # The same checkout without the submitted commit says nothing about this review.
        _git(self.tree, "reset", "--quiet", "--hard", self.base)
        self._write_board()
        board = self.board.read_text(encoding="utf-8")
        for fields in ({}, {"runner_status": "completed", "exit_code": 0, "runner_signal": None}):
            state = self._state(self._run(**fields))
            supervisor.poll_workers(self.config, state)
            self.assertEqual(state["workers"]["run-1"]["handoff_return_refusal"], "submission_head_mismatch")
            self.assertNotEqual(state["workers"]["run-1"]["status"], "completed")
            self.assertEqual(self.board.read_text(encoding="utf-8"), board)

    def test_interrupted_merge_goes_back_with_the_seal_its_owner_can_resume(self) -> None:
        self.addCleanup(_git, self.repo, "reset", "--quiet", "--hard", self.base)
        self.addCleanup(_git, self.tree, "reset", "--quiet", "--hard", self.head)
        (self.repo / "upstream.py").write_text("upstream = 1\n", encoding="utf-8")
        self._commit(self.repo, "upstream")
        _git(self.tree, "merge", "--quiet", "--no-commit", "dev")
        state = self._state(self._run(runner_status="completed", exit_code=0, runner_signal=None))
        supervisor.poll_workers(self.config, state)
        self.assertEqual(self._card()["status"], "in_progress")
        self.assertEqual(self._block(state)["reason"], "interrupted_merge")
        leased, message = self._owner_lease(state)
        self.assertTrue(leased, message)
        self.assertTrue(_git(self.tree, "rev-parse", "MERGE_HEAD"))

    # -- a run an older poll already closed --------------------------------

    def test_sealed_and_superseded_run_is_recovered_once(self) -> None:
        for event_pruned in (False, True):
            with self.subTest(event_pruned=event_pruned):
                self.setUp()
                state, _run = self._superseded_by_an_older_poll()
                if event_pruned:
                    del state["queue"]["events"]["evt-1"]
                # The loop as it was: every reviewer the scheduler picks is refused.
                for _ in range(2):
                    leased, message = self._reviewer_lease(state)
                    self.assertFalse(leased)
                    self.assertIn("2 dirty changes", message)
                # Another reviewer may have been assigned while the loop ran.
                self._write_board(reviewer="Codex", assignment_note="reassigned")

                supervisor.poll_workers(self.config, state)
                self._assert_returned_once(state)
                self.assertEqual("evt-1" in state["queue"]["events"], not event_pruned)

                board = self.board.read_text(encoding="utf-8")
                restarted = json.loads(json.dumps(state))
                supervisor.poll_workers(self.config, restarted)
                supervisor.poll_workers(self.config, restarted)
                self.assertEqual(self.board.read_text(encoding="utf-8"), board)
                self._assert_returned_once(restarted)

    def test_crash_between_the_board_write_and_the_state_save_returns_it_once(self) -> None:
        state, _run = self._superseded_by_an_older_poll()
        saved = json.loads(json.dumps(state))
        supervisor.poll_workers(self.config, state)
        # Even if the card is sent to review again untouched, this run had its turn.
        self._write_board(handoff_seal=self._card()["handoff_seal"])
        board = self.board.read_text(encoding="utf-8")
        supervisor.poll_workers(self.config, saved)
        self.assertEqual(self.board.read_text(encoding="utf-8"), board)
        self.assertEqual(saved["workers"]["run-1"]["handoff_return_refusal"], "already_returned_for_this_run")

    def test_boot_settlement_is_completed_by_the_first_poll(self) -> None:
        self._leave_unsubmitted_work()
        for fields in ({}, {"runner_status": "completed", "exit_code": 0, "runner_signal": None}):
            with self.subTest(**fields):
                self.setUp()
                self._leave_unsubmitted_work()
                state = self._state(self._run(**fields))
                supervisor.reconcile_runtime_on_boot(self.config, state)
                self.assertEqual(self._card()["status"], "review")
                supervisor.poll_workers(self.config, state)
                self._assert_returned_once(state)

    def test_board_write_lost_to_another_writer_is_retried(self) -> None:
        self._leave_unsubmitted_work()
        state = self._state(self._run())
        board = self.board.read_text(encoding="utf-8")
        with mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=False):
            supervisor.poll_workers(self.config, state)
        self._assert_kept_in_review(state, board)
        self.assertEqual(state["workers"]["run-1"]["handoff_return_refusal"], "board_commit_refused")
        supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)

    # -- resuming ----------------------------------------------------------

    def _queued(self) -> list[tuple[str, str]]:
        path = self.root / "event-queue.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [(event["target_agent"], event["reason"]) for event in map(json.loads, lines)]

    def _dispatch(self, state: dict) -> None:
        with (
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=self.head),
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        ):
            supervisor.dispatch_ready_tasks(self.config, state, provider_report={})

    def test_owner_resumes_once_and_only_a_new_submission_reaches_the_reviewer(self) -> None:
        state, _run = self._superseded_by_an_older_poll()
        supervisor.poll_workers(self.config, state)

        # The rejected run left a receipt, so nothing starts until the Supervisor answers it.
        self._dispatch(state)
        self.assertEqual(self._queued(), [])
        self.assertFalse(self._reviewer_lease(state)[0])
        board = json.loads(self.board.read_text(encoding="utf-8"))
        board["tasks"][0]["supervisor_retry"] = "run-1"
        self.board.write_text(json.dumps(board), encoding="utf-8")
        for _ in range(3):
            supervisor.poll_workers(self.config, state)
            self._dispatch(state)
        self.assertEqual(self._queued(), [("claude", "owned_in_progress_dispatch")])

        leased, message = self._owner_lease(state)
        self.assertTrue(leased, message)
        self._assert_work_intact()

        # The owner commits everything and submits the new head on the same PR.
        self.addCleanup(_git, self.tree, "push", "--quiet", "--force", "origin", f"{self.head}:refs/heads/{self.BRANCH}")
        self.addCleanup(_git, self.tree, "reset", "--quiet", "--hard", self.head)
        self._commit(self.tree, "finish the unsubmitted work")
        _git(self.tree, "push", "--quiet", "origin", self.BRANCH)
        new_head = _git(self.tree, "rev-parse", "HEAD")
        self.task = {**self._card(), "status": "review"}
        self.task["review_submission"] = {
            **self.task["review_submission"], "remote_sha": new_head, "verified_at": self._ago(0),
        }
        self._write_board()
        state["workers"]["run-2"] = self._run(
            run_id="run-2", queue_event_id="evt-2", started_at=self._ago(10),
            runner_status="completed", exit_code=0, runner_signal=None,
        )
        state["queue"]["events"]["evt-2"] = {"status": "started", "run_id": "run-2", "lease_owner": "run-2"}
        supervisor.poll_workers(self.config, state)
        self.assertEqual(state["workers"]["run-2"]["status"], "completed")
        self.assertEqual(self._card()["status"], "review")
        self.assertNotIn(self.TASK_ID, state["worker_worktrees"]["handoff_blocks"])
        leased, message = self._reviewer_lease(state)
        self.assertTrue(leased, message)
        self.assertEqual(_git(self.tree, "show", "HEAD:work.py") + "\n", self.UNSUBMITTED)

    # -- what must stay where it is ----------------------------------------

    def test_unproven_or_moved_responsibility_never_returns_the_card(self) -> None:
        other = {"run_id": "run-2", "task_id": self.TASK_ID, "agent_id": "codex", "provider": "codex", "pid": None}
        submission = lambda **changes: {"review_submission": {**self.task["review_submission"], **changes}}  # noqa: E731
        cases = {
            ("another owner", None): lambda state, run: self._write_board(owner="Codex2"),
            ("dispatched for another owner", "owner_moved_since_dispatch"): lambda state, run: run["request_snapshot"]["metadata"]["task"].update(owner="codex2"),
            ("reviewer run", None): lambda state, run: run["request_snapshot"].update(reason="review_ready_dispatch"),
            ("helper claim", "helper_claim_present"): lambda state, run: self._write_board(
                helper_execution_lease={"claimed_by": "Codex", "lease_expires_at": self._ago(-600)}
            ),
            ("another head", "submission_head_mismatch"): lambda state, run: self._write_board(**submission(remote_sha="b" * 40)),
            ("another branch", "submission_incomplete"): lambda state, run: self._write_board(**submission(branch=f"{self.BRANCH}-clean")),
            ("another PR", "submission_pr_mismatch"): lambda state, run: self._write_board(pr_number=2191),
            ("no submission", "submission_incomplete"): lambda state, run: self._write_board(review_submission=None),
            ("submission without a time", "submission_time_unproven"): lambda state, run: self._write_board(**submission(verified_at=None)),
            ("submission time unreadable", "submission_time_unproven"): lambda state, run: self._write_board(**submission(verified_at="yesterday")),
            ("submission time without a zone", "submission_time_unproven"): lambda state, run: self._write_board(**submission(verified_at="2026-12-27T01:00:00")),
            ("reopen time unreadable", "reopen_time_unproven"): lambda state, run: self._write_board(last_reopened_at="yesterday"),
            ("submitted by a helper", "submitted_by_another_agent"): lambda state, run: self._write_board(**submission(submitted_by="Codex")),
            ("submitter not recorded", "submitted_by_another_agent"): lambda state, run: self._write_board(**submission(submitted_by=None)),
            ("submitted after the seal", "seal_is_from_an_earlier_generation"): lambda state, run: self._write_board(**submission(verified_at=self._ago(-60))),
            ("returned after the seal", "seal_is_from_an_earlier_generation"): lambda state, run: self._write_board(last_reopened_at=self._ago(-60)),
            ("review running", "another_run_in_flight"): lambda state, run: state["workers"].update({"run-2": {**other, "status": "running"}}),
            ("review parked", "another_run_in_flight"): lambda state, run: state["workers"].update({"run-2": {**other, "status": "waiting_approval"}}),
            ("newer owner run", "newer_owner_run"): lambda state, run: state["workers"].update(
                {"run-2": self._run(run_id="run-2", status="failed", started_at=self._ago(5), queue_event_id="evt-2")}
            ),
            ("owner run of the same second", "newer_owner_run"): lambda state, run: state["workers"].update(
                {"run-2": self._run(run_id="run-2", status="failed", started_at=run["started_at"].replace("Z", "+00:00"))}
            ),
            ("newer owner run in another zone", "newer_owner_run"): lambda state, run: (
                run.update(started_at="2026-12-27T01:00:00Z"),
                state["workers"].update({"run-2": self._run(run_id="run-2", status="failed", started_at="2026-12-26T20:00:00-08:00")}),
            ),
            ("owner run without a start", "newer_owner_run"): lambda state, run: state["workers"].update(
                {"run-2": self._run(run_id="run-2", status="failed", started_at=None)}
            ),
            ("own start not recorded", "newer_owner_run"): lambda state, run: (
                run.pop("started_at"),
                state["workers"].update({"run-2": self._run(run_id="run-2", status="failed", started_at=self._ago(9000))}),
            ),
            ("owner process alive", "writer_alive"): lambda state, run: run.update(child_pid=os.getpid()),
            ("approval pending", "pending_approval"): lambda state, run: self._approvals([{"approval_id": "ap-1", "worker_run_id": "run-1"}]),
            ("task approval pending", "pending_approval"): lambda state, run: self._approvals([{"approval_id": "ap-1", "task_id": self.TASK_ID}]),
            ("not dispatchable", "held_for_human"): lambda state, run: self._write_board(non_dispatchable=True),
            ("waiting for a human", "held_for_human"): lambda state, run: self._write_board(waiting_for="Human/Ops"),
            ("human gate", "held_for_human"): lambda state, run: self._write_board(task_class="human_gate"),
            ("approved", None): lambda state, run: self._write_board(status="review_approved", approved_head=self.head),
            ("approval recorded", "review_already_decided"): lambda state, run: self._write_board(approved_head=self.head),
            ("pre-review recorded", "review_already_decided"): lambda state, run: self._write_board(pre_review=self._pre_review()),
            ("event moved", "queue_event_moved"): lambda state, run: state["queue"]["events"]["evt-1"].update(run_id="run-9", lease_owner="run-9"),
            ("seal of another head", "seal_mismatch:head_changed"): lambda state, run: self._block(state).update(head_sha=self.base),
            ("seal of other bytes", "seal_mismatch:dirt_changed"): lambda state, run: self._block(state).update(dirt_fingerprint="0" * 64),
            ("seal of another checkout", "seal_mismatch:workspace_changed"): lambda state, run: self._block(state).update(workspace_path=str(self.repo)),
            ("seal of another owner", "seal_mismatch:owner_changed"): lambda state, run: self._block(state).update(owner="Codex2"),
            ("seal without a time", "seal_time_unproven"): lambda state, run: self._block(state).pop("sealed_at"),
            ("seal of another run", None): lambda state, run: self._block(state).update(source_run_id="run-0"),
        }
        sealed, _run = self._superseded_by_an_older_poll()
        # None: not this owner's run behind a review at all, so nothing is even judged.
        for (name, refusal), change in cases.items():
            with self.subTest(case=name):
                self.setUp()
                self._leave_unsubmitted_work()
                state = copy.deepcopy(sealed)
                run = state["workers"]["run-1"]
                change(state, run)
                board = self.board.read_text(encoding="utf-8")
                supervisor.poll_workers(self.config, state)
                self.assertEqual((run["status"], run.get("handoff_return_refusal")), ("superseded", refusal))
                # The untouched dirty checkout is what refuses the reviewer; one lease proves it below.
                self._assert_kept_in_review(state, board, try_lease=False)
        self.assertFalse(self._reviewer_lease(copy.deepcopy(sealed))[0])

    def _pre_review(self) -> dict:
        import ai_status

        note = {"binding": ai_status.pre_review_binding(self.task), "message": "findings", "at": self._ago(0)}
        self.assertTrue(ai_status.current_pre_review({**self.task, "pre_review": note}))
        return note

    def test_an_older_owner_run_does_not_hold_the_newest_one(self) -> None:
        state, run = self._superseded_by_an_older_poll()
        run["started_at"] = "2026-12-27T01:00:00Z"
        # Later as text, earlier as a time.
        state["workers"]["run-0"] = self._run(run_id="run-0", status="failed", started_at="2026-12-27T08:00:00+08:00")
        supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)

    def _block(self, state: dict) -> dict:
        return state["worker_worktrees"]["handoff_blocks"][self.TASK_ID]

    def test_bytes_changed_after_the_seal_are_not_handed_to_anyone(self) -> None:
        state, run = self._superseded_by_an_older_poll()
        (self.tree / "new_case.py").write_text("someone else\n", encoding="utf-8")
        board = self.board.read_text(encoding="utf-8")
        self.assertTrue(supervisor.poll_workers(self.config, state), "a new refusal is on the run and must be saved")
        self.assertEqual(self.board.read_text(encoding="utf-8"), board)
        self.assertEqual(run["handoff_return_refusal"], "seal_mismatch:dirt_changed")
        # The reason is reported when it first holds, not on every poll.
        self.assertFalse(supervisor.poll_workers(self.config, state))
        self.assertEqual(len(self._activity("worker_handoff_return_refused")), 1)
        self.assertFalse(self._reviewer_lease(state)[0])

    def test_a_refusal_ends_when_its_cause_does(self) -> None:
        self._leave_unsubmitted_work()
        self._approvals([{"approval_id": "ap-1", "worker_run_id": "run-0", "task_id": self.TASK_ID}])
        state = self._state(self._run(runner_status="completed", exit_code=0, runner_signal=None))
        board = self.board.read_text(encoding="utf-8")
        supervisor.poll_workers(self.config, state)
        self._assert_kept_in_review(state, board)
        self.assertEqual(state["workers"]["run-1"]["status"], "failed")
        self._approvals([])
        supervisor.poll_workers(self.config, state)
        self._assert_returned_once(state)

    def test_a_clean_checkout_refused_for_its_head_is_retried_when_the_cause_ends(self) -> None:
        """Nothing dirty to preserve, so only the recorded seal can bring the run back."""
        self.addCleanup(_git, self.tree, "reset", "--quiet", "--hard", self.head)
        (self.tree / "work.py").write_text(self.UNSUBMITTED, encoding="utf-8")
        self._commit(self.tree, "committed but never submitted")
        later = _git(self.tree, "rev-parse", "HEAD")
        reviewer = {"run_id": "run-2", "task_id": self.TASK_ID, "agent_id": "codex", "provider": "codex", "pid": None}
        causes = {
            "pending_approval": (
                lambda state: self._approvals([{"approval_id": "ap-1", "worker_run_id": "run-0", "task_id": self.TASK_ID}]),
                lambda state: self._approvals([]),
            ),
            "another_run_in_flight": (
                lambda state: state["workers"].update({"run-2": {**reviewer, "status": "waiting_approval"}}),
                lambda state: state["workers"]["run-2"].update(status="failed"),
            ),
        }
        exits = {"clean exit": {"runner_status": "completed", "exit_code": 0, "runner_signal": None}, "stopped": {}}
        for (refusal, (begin, end)), (name, fields) in itertools.product(causes.items(), exits.items()):
            with self.subTest(cause=refusal, exit=name):
                self.setUp()
                (self.tree / "work.py").write_text(self.UNSUBMITTED, encoding="utf-8")
                state = self._state(self._run(**fields))
                run = state["workers"]["run-1"]
                begin(state)
                board = self.board.read_text(encoding="utf-8")
                supervisor.poll_workers(self.config, state)
                self.assertEqual(run["handoff_return_refusal"], refusal)
                self.assertIn(run["status"], {"failed", "superseded"})
                self.assertEqual(self.board.read_text(encoding="utf-8"), board)

                restarted = json.loads(json.dumps(state))
                end(restarted)
                for _ in range(3):
                    supervisor.poll_workers(self.config, restarted)
                self.assertEqual(self._card()["status"], "in_progress")
                self.assertEqual(self._card()["handoff_seal"]["reason"], "review_head_mismatch")
                self.assertEqual(len(self._activity("worker_handoff_seal_rejected")), 1)
                self.assertEqual(len(self._activity("worker_handoff_rejected")), 1)
                self.assertEqual(self._block(restarted)["rejection_count"], 1)

                # A checkout that moved on since is not what was refused.
                self._write_board()
                end(state)
                _git(self.tree, "commit", "--quiet", "--allow-empty", "-m", "someone else")
                supervisor.poll_workers(self.config, state)
                self.assertEqual(run["handoff_return_refusal"], "seal_mismatch:seal_changed")
                self.assertEqual(self.board.read_text(encoding="utf-8"), board)
                _git(self.tree, "reset", "--quiet", "--hard", later)

    # -- unchanged outcomes --------------------------------------------------

    def test_clean_submission_goes_to_the_reviewer(self) -> None:
        for name, fields, expected in (
            ("clean exit", {"runner_status": "completed", "exit_code": 0, "runner_signal": None}, "completed"),
            ("stopped", {}, "superseded"),
        ):
            with self.subTest(exit=name):
                self.setUp()
                board = self.board.read_text(encoding="utf-8")
                state = self._state(self._run(**fields))
                supervisor.poll_workers(self.config, state)
                self.assertEqual(state["workers"]["run-1"]["status"], expected)
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "completed")
                self.assertEqual(self.board.read_text(encoding="utf-8"), board)
                self.assertEqual(state["provider_guardrails"]["task_failure_streaks"], {})
                leased, message = self._reviewer_lease(state)
                self.assertTrue(leased, message)

    def test_real_reassignment_still_supersedes_the_former_owner(self) -> None:
        self._leave_unsubmitted_work()
        for status in ("in_progress", "review"):
            with self.subTest(status=status):
                self._write_board(owner="Codex2", status=status)
                board = self.board.read_text(encoding="utf-8")
                state = self._state(self._run())
                supervisor.poll_workers(self.config, state)
                self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "completed")
                self.assertEqual(state["worker_worktrees"]["handoff_blocks"], {})
                self._assert_kept_in_review(state, board)


if __name__ == "__main__":
    unittest.main()
