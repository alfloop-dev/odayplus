from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

THIS_DIR = Path(__file__).resolve().parent
ROOT_DIR = THIS_DIR.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import runtime_state
import supervisor
import worker_failure_policy
import worker_runner
import worker_workspace
import worktree_cleanliness
from adapters.base import DeliveryRequest
from worktree_cleanliness import inspect_worktree


class ReviewerRosterTests(unittest.TestCase):
    def setUp(self):
        self.config = {"agents": {"writer": {"display_name": "Claude"},
                                  "codex": {"display_name": "Codex"},
                                  "newlane": {"display_name": "NewLane"},
                                  "slot": {"display_name": "Slot", "dispatch_slot_for": "codex"}}}

    def candidates(self, current="Claude", task=None):
        return supervisor.get_agent_reassignment_candidates(
            self.config, current, role="reviewer", task=task)

    def test_discovery_canonicalizes_id_and_name_and_excludes_slots(self):
        for name in ("Claude", "claude", " CLAUDE ", "writer", "Writer"):
            self.assertEqual(self.candidates(name), ["Codex", "NewLane"])
        self.assertEqual(self.candidates("Human/Ops"), [])

    def test_operator_rule_is_binding_even_when_empty(self):
        mapping = {"writer": ["codex", "Codex", "Retired", "Slot", "Claude"]}
        self.config["worker_reassignment"] = {"reviewer_fallbacks": mapping}
        self.assertEqual(self.candidates(" claude "), ["Codex"])
        mapping["writer"] = []
        self.assertEqual(self.candidates(), [])
        mapping.clear()
        self.assertEqual(self.candidates(), ["Codex", "NewLane"])

    def test_disabled_lane_and_task_hold_do_not_dispatch(self):
        self.config["agents"]["newlane"]["disabled"] = True
        self.assertNotIn("NewLane", self.candidates())
        self.assertEqual(self.candidates(task={"id":"T", "non_dispatchable":True}), [])


class WorkerFailurePolicyAuthorityTests(unittest.TestCase):
    """Tests verifying structured failure authority and quota detection rules."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config: dict[str, Any] = {
            "paths": {
                "activity_log": str(Path(self.tmpdir.name) / "activity.jsonl"),
            },
            "worker_retry": {
                "max_attempts": 3,
                "transient_error_patterns": ["retryablequotaerror", "resource_exhausted"],
            },
            "provider_guardrails": {
                "pause_on_capacity_failure": True,
                "pause_on_auth_failure": True,
                "capacity_pause_seconds": 900,
                "quota_terminal_pause_seconds": 900,
            },
            "providers": {
                "codex": {"dispatch_group": "codex"},
                "codex2": {"dispatch_group": "codex"},
            },
            "agents": {
                "codex": {"provider": "codex", "account_pool": "codex"},
                "codex2": {"provider": "codex2", "account_pool": "codex"},
            },
            "account_pools": {
                "codex": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["codex", "codex2", "codex3"],
                }
            },
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _make_worker_log(self, text: str) -> tuple[tempfile.TemporaryDirectory, dict[str, Any]]:
        tmpdir = tempfile.TemporaryDirectory()
        log_path = Path(tmpdir.name) / "worker.log"
        log_path.write_text(text, encoding="utf-8")
        worker = {
            "run_id": "run-test-001",
            "task_id": "ORCH-PROVIDER-QUOTA-SIGNAL-AUTHORITY-001",
            "provider": "codex",
            "agent_id": "codex",
            "log_path": str(log_path),
            "pid": 999999,
        }
        return tmpdir, worker

    def test_completed_worker_detect_failure_returns_none(self) -> None:
        """A worker marked completed must not scan log tail or return failure reason."""
        tmpdir, worker = self._make_worker_log("ERROR: You've hit your usage limit. Try again at 7:00 PM.\n")
        try:
            worker["status"] = "completed"
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

    def test_zero_exit_worker_detect_failure_returns_none_even_with_error_in_log(self) -> None:
        """A worker that exited with code 0 must not return failure reason even if log contains error text."""
        tmpdir, worker = self._make_worker_log(
            "Cloud Run API quota exceeded\n"
            "ERROR: You've hit your usage limit. Try again at 7:00 PM.\n"
            "Completed task successfully.\n"
        )
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

    def test_completed_worker_mark_provider_dispatch_paused_returns_false(self) -> None:
        """A completed worker must never establish a provider pause."""
        state: dict[str, Any] = {}
        worker = {
            "run_id": "run-1",
            "task_id": "TASK-1",
            "provider": "codex",
            "status": "completed",
            "exit_code": 0,
        }
        paused = worker_failure_policy.mark_provider_dispatch_paused(
            self.config,
            state,
            "codex",
            "ERROR: You've hit your usage limit. Try again at 7:00 PM.",
            failure_kind="quota_terminal",
            pause_kind="quota_terminal",
            worker=worker,
        )
        self.assertFalse(paused)
        self.assertNotIn("codex", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))

    def test_zero_exit_worker_mark_provider_dispatch_paused_returns_false(self) -> None:
        """A zero-exit worker must never establish a provider pause."""
        state: dict[str, Any] = {}
        worker = {
            "run_id": "run-2",
            "task_id": "TASK-2",
            "provider": "codex",
            "status": "running",
            "exit_code": 0,
            "runner_status": "completed",
        }
        paused = worker_failure_policy.mark_provider_dispatch_paused(
            self.config,
            state,
            "codex",
            "402 You have no quota",
            failure_kind="quota_terminal",
            pause_kind="quota_terminal",
            worker=worker,
        )
        self.assertFalse(paused)
        self.assertNotIn("codex", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))

    def test_signal_termination_skips_log_scan_but_is_not_success(self) -> None:
        """A signal is structured termination: skip stale logs, but do not call it success."""
        for runner_status, exit_code, signal_value in (
            ("completed", 0, 15),
            ("failed", -15, 15),
        ):
            with self.subTest(runner_status=runner_status, exit_code=exit_code):
                tmpdir, worker = self._make_worker_log("ERROR: You've hit your usage limit.\n")
                try:
                    worker.update(
                        {
                            "status": "running",
                            "runner_status": runner_status,
                            "exit_code": exit_code,
                            "runner_signal": signal_value,
                        }
                    )
                    self.assertTrue(worker_failure_policy.worker_was_terminated(worker))
                    self.assertTrue(worker_failure_policy.worker_log_scan_should_be_skipped(worker))
                    self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
                    self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))

                    state: dict[str, Any] = {}
                    paused = worker_failure_policy.mark_provider_dispatch_paused(
                        self.config,
                        state,
                        "codex",
                        "402 You have no quota",
                        failure_kind="quota_terminal",
                        pause_kind="quota_terminal",
                        worker=worker,
                    )
                    self.assertFalse(paused)
                    self.assertNotIn("codex", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))
                finally:
                    tmpdir.cleanup()

    def test_completed_lifecycle_status_skips_scan_without_proving_success(self) -> None:
        """Lifecycle completion suppresses stale log parsing, even without runner proof."""
        tmpdir, worker = self._make_worker_log("ERROR: You've hit your usage limit.\n")
        try:
            worker["status"] = "completed"
            self.assertTrue(worker_failure_policy.worker_log_scan_should_be_skipped(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

    def test_nonzero_exit_real_cli_quota_still_detects_and_pauses(self) -> None:
        """A failed nonzero runner must still surface a real CLI quota signal."""
        tmpdir, worker = self._make_worker_log(
            "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage.\n"
        )
        try:
            worker.update({"status": "running", "runner_status": "failed", "exit_code": 1})
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "quota_terminal")
            state: dict[str, Any] = {}
            self.assertTrue(
                worker_failure_policy.mark_provider_dispatch_paused(
                    self.config,
                    state,
                    "codex",
                    reason,
                    failure_kind=str(failure["kind"]),
                    pause_kind=str(failure["kind"]),
                    worker=worker,
                )
            )
            self.assertIn("codex", state["provider_guardrails"]["dispatch_pauses"])
            self.assertEqual(state["account_pool_runtime"]["codex"]["state"], "cooldown")
        finally:
            tmpdir.cleanup()

    def test_completed_with_failed_nonzero_exit_real_cli_quota_detects_and_fences(self) -> None:
        """Worker with lifecycle status completed but explicit failed/exit1 must still detect real CLI quota and fence pool."""
        tmpdir, worker = self._make_worker_log(
            "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage.\n"
        )
        try:
            worker.update(
                {
                    "run_id": "run-comp-failed",
                    "task_id": "TASK-COMP-FAIL",
                    "provider": "codex",
                    "status": "completed",
                    "runner_status": "failed",
                    "exit_code": 1,
                }
            )
            self.assertFalse(worker_failure_policy.worker_log_scan_should_be_skipped(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "quota_terminal")
            state: dict[str, Any] = {}
            paused = worker_failure_policy.mark_provider_dispatch_paused(
                self.config,
                state,
                "codex",
                reason,
                failure_kind=str(failure["kind"]),
                pause_kind=str(failure["kind"]),
                worker=worker,
            )
            self.assertTrue(paused)
            self.assertIn("codex", state["provider_guardrails"]["dispatch_pauses"])
            self.assertEqual(state["account_pool_runtime"]["codex"]["state"], "cooldown")
        finally:
            tmpdir.cleanup()

    def test_status_file_failed_nonzero_exit_real_cli_quota_detects_and_fences(self) -> None:
        """Worker with status file indicating failed exit 1 must detect real CLI quota and fence pool."""
        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = Path(tmpdir) / "runner_status.json"
            status_path.write_text('{"status": "failed", "exit_code": 1}', encoding="utf-8")
            log_path = Path(tmpdir) / "worker.log"
            log_path.write_text(
                "API Error: quota exceeded for current billing cycle\n",
                encoding="utf-8",
            )
            worker = {
                "run_id": "run-stat-file-failed",
                "task_id": "TASK-STAT-FAIL",
                "provider": "codex",
                "status": "completed",
                "runner_status_path": str(status_path),
                "log_path": str(log_path),
            }
            self.assertFalse(worker_failure_policy.worker_log_scan_should_be_skipped(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "quota_terminal")
            state: dict[str, Any] = {}
            paused = worker_failure_policy.mark_provider_dispatch_paused(
                self.config,
                state,
                "codex",
                reason,
                failure_kind=str(failure["kind"]),
                pause_kind=str(failure["kind"]),
                worker=worker,
            )
            self.assertTrue(paused)
            self.assertIn("codex", state["provider_guardrails"]["dispatch_pauses"])
            self.assertEqual(state["account_pool_runtime"]["codex"]["state"], "cooldown")

    def test_cloud_run_quota_exceeded_not_detected_as_worker_failure(self) -> None:
        """Task log containing Cloud Run API quota exceeded string must not be detected as worker failure."""
        for text in (
            "Cloud Run API quota exceeded\n",
            "google.api_core.exceptions.ResourceExhausted: 429 Quota exceeded for quota metric 'Cloud Run API quota exceeded'\n",
            "+ raise RuntimeError('Cloud Run API quota exceeded')\n",
            "assert 'Cloud Run API quota exceeded' in str(exc)\n",
        ):
            tmpdir, worker = self._make_worker_log(text)
            try:
                self.assertIsNone(worker_failure_policy.detect_worker_failure(worker), f"Failed for: {text}")
            finally:
                tmpdir.cleanup()

    def test_cloud_run_quota_exceeded_classified_as_terminal_not_quota_terminal(self) -> None:
        """Cloud Run API quota exceeded must classify as terminal, never quota_terminal."""
        worker = {"provider": "codex"}
        for phrase in (
            "Cloud Run API quota exceeded",
            "google.api_core.exceptions.ResourceExhausted: Quota exceeded for quota metric 'Cloud Run API quota exceeded'",
            "RuntimeError: Cloud Run API quota exceeded",
        ):
            res = worker_failure_policy.classify_worker_failure(self.config, worker, phrase)
            self.assertNotEqual(res.get("kind"), "quota_terminal", f"Misclassified as quota_terminal: {phrase}")
            self.assertFalse(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_cloud_run_quota_exceeded_never_fences_account_pool(self) -> None:
        """Cloud Run API quota exceeded must never fence account pool or pause dispatch."""
        worker = {"provider": "codex", "task_id": "TASK-1", "run_id": "run-1"}
        res = worker_failure_policy.classify_worker_failure(self.config, worker, "Cloud Run API quota exceeded")
        kind = res.get("kind")
        self.assertFalse(worker_failure_policy.is_terminal_quota_failure_kind(kind))
        self.assertFalse(worker_failure_policy.should_pause_dispatch_for_failure_kind(kind))

    def test_real_codex_usage_limit_classified_as_quota_terminal(self) -> None:
        """Real Codex CLI usage limit error must classify as quota_terminal."""
        worker = {"provider": "codex"}
        reason = "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 7:00 PM."
        res = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_real_antigravity_quota_classified_as_quota_terminal(self) -> None:
        """Real Antigravity agy quota error must classify as quota_terminal."""
        worker = {"provider": "antigravity3"}
        reason = "Error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h21m32s."
        res = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_real_claude_session_limit_classified_as_quota_terminal(self) -> None:
        """Real Claude session limit must classify as quota_terminal."""
        worker = {"provider": "claude"}
        reason = "You've hit your session limit · resets 5pm (UTC)"
        res = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_claude_weekly_limit_uses_the_failed_cli_result(self) -> None:
        banner = "You've hit your weekly limit · resets Dec 14, 12pm (UTC)"
        rate_event = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "seven_day", "resetsAt": 1797249600,
        }}
        result = {"type": "result", "is_error": True, "api_error_origin": "first_party",
                  "api_error_status": 429, "api_error": "usage_limit_reached", "result": banner}
        events = [rate_event, {"type": "assistant", "error": "rate_limit"}, result]
        tmpdir, worker = self._make_worker_log("\n".join(map(json.dumps, events)))
        self.addCleanup(tmpdir.cleanup)
        worker.update(provider="claude2", exit_code=1)
        reason = worker_failure_policy.detect_worker_failure(worker)
        self.assertEqual(reason, banner)
        failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(failure["kind"], "quota_terminal")
        self.assertFalse(failure["transient"])
        self.assertEqual(
            worker_failure_policy.parse_quota_retry_hint(reason, now=datetime(2026, 12, 11, tzinfo=UTC)),
            datetime.fromtimestamp(rate_event["rate_limit_info"]["resetsAt"], UTC),
        )

        worker.update(exit_code=0, runner_status="completed")
        self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        self.assertIsNone(worker_failure_policy.detect_zero_exit_provider_quota_banner(self.config, worker))
        worker.update(provider="pi", exit_code=1, runner_status="failed")
        self.assertNotEqual(worker_failure_policy.detect_worker_failure(worker), banner)

    def test_weekly_limit_quotation_cannot_pause_a_provider(self) -> None:
        banner = "You've hit your weekly limit · resets Dec 14, 12pm (UTC)"
        for record in (
            {"type": "assistant", "error": "rate_limit", "message": {"content": banner}},
            {"type": "result", "is_error": False, "result": banner},
            {"type": "result", "is_error": True, "result": banner},
            {"type": "result", "is_error": True, "api_error": "usage_limit_reached",
             "api_error_origin": "gateway", "api_error_status": 429, "result": banner},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "seven_day"}},
        ):
            with self.subTest(record=record):
                tmpdir, worker = self._make_worker_log(json.dumps(record))
                self.addCleanup(tmpdir.cleanup)
                worker.update(provider="claude", exit_code=1)
                reason = worker_failure_policy.detect_worker_failure(worker)
                failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
                self.assertNotEqual(failure["kind"], "quota_terminal")
        self.assertNotEqual(
            worker_failure_policy.classify_worker_failure(self.config, {"provider": "pi"}, banner)["kind"],
            "quota_terminal",
        )

    def test_claude_weekly_limit_reset_at_year_boundary(self) -> None:
        self.assertEqual(
            worker_failure_policy.parse_quota_retry_hint(
                "You've hit your weekly limit · resets Jan 2, 12am (UTC)",
                now=datetime(2026, 12, 30, tzinfo=UTC),
            ),
            datetime(2027, 1, 2, tzinfo=UTC),
        )

    def test_claude_weekly_limit_poll_fences_only_its_account_with_capped_probe(self) -> None:
        weekly = "You've hit your weekly limit · resets "
        session = "You've hit your session limit · resets "
        # The same reset instant written in either named zone must fence the
        # account identically: capped when far away, exact when within the cap.
        far = datetime(2026, 12, 25, 23, 45, 23, tzinfo=UTC)
        near = datetime(2026, 12, 26, 21, 45, 23, tzinfo=UTC)
        reset = "2026-12-26T22:11:00Z"
        cases = [(weekly + "Dec 14, 12pm (UTC)", datetime(2026, 12, 11, 23, 45, 23, tzinfo=UTC),
                  "2026-12-14T12:00:00Z", True, "2026-12-12T00:45:23Z")]
        for banner in (
            weekly + "Dec 26, 10:11pm (UTC)",
            weekly + "Dec 27, 6:11am (Asia/Taipei)",
            session + "10:11pm (UTC)",
            session + "6:11am (Asia/Taipei)",
        ):
            cases += [(banner, far, reset, True, "2026-12-26T00:45:23Z"), (banner, near, reset, False, reset)]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        for (provider, pool_id), (banner, now, hint_until, capped, blocked_until) in product(
            (("claude", "claude_main"), ("claude2", "claude_lupin")), cases,
        ):
            with self.subTest(provider=provider, banner=banner, now=now):
                result = {
                    "type": "result", "is_error": True, "api_error_origin": "first_party",
                    "api_error_status": 429, "api_error": "usage_limit_reached", "result": banner,
                }
                tmpdir, worker = self._make_worker_log(json.dumps(result))
                self.addCleanup(tmpdir.cleanup)
                worker.update(provider=provider, agent_id=provider, mode="claude_cli",
                              status="running", runner_status="failed", exit_code=1)
                config = {
                    **self.config,
                    "providers": {name: {"delivery_mode": "claude_cli"} for name in ("claude", "claude2")},
                    "agents": {
                        "claude": {"provider": "claude", "account_pool": "claude_main"},
                        "claude2": {"provider": "claude2", "account_pool": "claude_lupin"},
                    },
                    "account_pools": {
                        "claude_main": {"enabled": True, "max_concurrent": 5},
                        "claude_lupin": {"enabled": True, "max_concurrent": 2},
                    },
                    "provider_guardrails": {**self.config["provider_guardrails"],
                                            "quota_terminal_hint_max_seconds": 3600},
                }
                state = {"workers": {worker["run_id"]: worker}}
                task = {"id": worker["task_id"], "owner": provider, "status": "in_progress"}
                # Exercise the production poll branch. Only external I/O and
                # actor reassignment are mocked; detection, streak accounting,
                # retry decision, pause writer and pool admission remain real.
                with (
                    mock.patch.object(supervisor, "load_approval_state", return_value={}),
                    mock.patch.object(supervisor, "load_status", return_value={"tasks": [task]}),
                    mock.patch.object(supervisor, "pid_is_alive", return_value=False),
                    mock.patch.object(supervisor, "preserve_dead_worker_worktree"),
                    mock.patch.object(supervisor, "observe_worker_worktree_activity", return_value=False),
                    mock.patch.object(supervisor, "write_failure_evidence", return_value=None),
                    mock.patch.object(supervisor, "utc_now", return_value=now.isoformat()),
                    mock.patch.object(supervisor, "datetime", Clock),
                ):
                    self.assertTrue(supervisor.poll_workers(config, state, provider_report={}))
                    self.assertEqual(
                        worker_failure_policy.pending_dispatch_failure(state, task, provider),
                        worker["run_id"],
                    )
                    self.assertEqual(worker["status"], "failed")
                    self.assertEqual(worker_failure_policy.record_task_failure_streak(
                        state, worker, banner, failure_kind="quota_terminal"), 0)
                    pause = supervisor.current_provider_dispatch_pause(state, provider, config)
                    self.assertEqual(pause["failure_kind"], "quota_terminal")
                    self.assertEqual(pause["hint_blocked_until"], hint_until)
                    self.assertIs(pause["hint_capped"], capped)
                    self.assertEqual(pause["blocked_until"], blocked_until)
                    self.assertEqual(state["account_pool_runtime"][pool_id]["next_probe_at"], pause["blocked_until"])
                    self.assertEqual(supervisor.account_pool_effective_concurrency(config, state, provider), 0)
                    other = "claude2" if provider == "claude" else "claude"
                    self.assertFalse(supervisor.provider_dispatch_paused(config, state, other))
                    self.assertGreater(supervisor.account_pool_effective_concurrency(config, state, other), 0)

    def test_claude_weekly_limit_preserves_capacity_and_log_authority(self) -> None:
        banner = "You've hit your weekly limit · resets Dec 14, 12pm (UTC)"
        quota_result = {
            "type": "result", "is_error": True, "api_error_origin": "first_party",
            "api_error_status": 429, "api_error": "usage_limit_reached", "result": banner,
        }
        for text, updates, expected_kind in (
            (json.dumps({"type": "assistant", "error": "rate_limit", "api_error_status": 429}) + "\n"
             + json.dumps({**quota_result, "api_error": "rate_limit_error", "result": "Status: 429"}), {}, "capacity_retryable"),
            ("Status: 429\n", {}, "capacity_retryable"),
            (json.dumps({"type": "user", "message": {"role": "user", "content": [quota_result]}}), {}, "terminal"),
            ("Exited 1 in 0.1s:\n" + json.dumps(quota_result), {}, "terminal"),
            (json.dumps({**quota_result, "event_id": "quoted-fixture"}), {}, "terminal"),
            (json.dumps(quota_result), {"runner_signal": 15}, "terminal"),
            ("AssertionError: expected " + banner + " to be hidden", {}, "terminal"),
        ):
            with self.subTest(text=text, updates=updates):
                tmpdir, worker = self._make_worker_log(text)
                self.addCleanup(tmpdir.cleanup)
                worker.update(provider="claude", runner_status="failed", exit_code=1, **updates)
                reason = supervisor.detect_worker_failure(worker)
                failure = supervisor.classify_worker_failure(self.config, worker, reason)
                self.assertEqual(failure["kind"], expected_kind)
                self.assertEqual(failure["transient"], expected_kind == "capacity_retryable")

    def test_quota_dated_resets_preserve_session_codex_and_stale_hints(self) -> None:
        now = datetime(2026, 12, 11, 23, tzinfo=UTC)
        reset = datetime(2026, 12, 26, 22, 11, tzinfo=UTC)
        # Already the 26th in Taipei; both clock times below have passed today.
        rolled = datetime(2026, 12, 25, 23, 45, 23, tzinfo=UTC)
        # Still the 26th in UTC but the 27th in Taipei; neither has passed.
        split = datetime(2026, 12, 26, 20, tzinfo=UTC)
        for reason, base, expected in (
            ("You've hit your session limit · resets 5pm (UTC)", now, datetime(2026, 12, 12, 17, tzinfo=UTC)),
            ("Try again at Dec 14, 2026 12pm UTC", now, datetime(2026, 12, 14, 12, tzinfo=UTC)),
            ("resets Dec 14, 12pm (UTC)", now, datetime(2026, 12, 14, 12, tzinfo=UTC)),
            ("resets Dec 14, 12am (Asia/Taipei)", now, datetime(2026, 12, 13, 16, tzinfo=UTC)),
            ("resets Dec 31, 12pm (UTC)", datetime(2027, 1, 1, tzinfo=UTC), datetime(2026, 12, 31, 12, tzinfo=UTC)),
            ("resets Dec 10, 12pm (UTC)", now, datetime(2026, 12, 10, 12, tzinfo=UTC)),
            ("resets Dec 32, 12pm (UTC)", now, None),
            ("resets Dec 14, 25:00 (UTC)", now, None),
            ("Try again at Dec 26th, 2026 10:11 PM (UTC)", rolled, reset),
            ("Try again at Dec 27th, 2026 6:11 AM (Asia/Taipei)", rolled, reset),
            ("resets Dec 26, 10:11pm (UTC)", rolled, reset),
            ("resets Dec 27, 6:11am (Asia/Taipei)", rolled, reset),
            ("resets 10:11pm (UTC)", rolled, reset),
            ("resets 6:11am (Asia/Taipei)", rolled, reset),
            ("resets 10:11pm (UTC)", split, reset),
            ("resets 6:11am (Asia/Taipei)", split, reset),
            ("resets 10:11pm (UTC)", reset, reset + timedelta(days=1)),
            ("resets 6:11am (Asia/Taipei)", reset, reset + timedelta(days=1)),
            ("resets 6:11am Asia/Taipei", split, reset),
            ("resets 5:11pm (America/New_York)", split, reset),
            ("Try again at Dec 26th, 2026 5:11 PM (America/New_York)", rolled, reset),
        ):
            with self.subTest(reason=reason, base=base):
                self.assertEqual(supervisor.parse_quota_retry_hint(reason, now=base), expected)

    def test_quota_reset_without_a_zone_uses_the_host_timezone(self) -> None:
        """Codex prints its reset in the worker host's local time and names no zone."""
        program = (
            "import json, sys, time\n"
            "from datetime import datetime\n"
            "import supervisor\n"
            "if time.strftime('%Z') != sys.argv[1]: sys.exit('host timezone not applied: ' + time.strftime('%Z'))\n"
            "for reason, now in json.loads(sys.argv[2]):\n"
            "    print(supervisor.parse_quota_retry_hint(reason, now=datetime.fromisoformat(now)).isoformat())\n"
        )
        rolled = "2026-12-25T23:45:23+00:00"
        split = "2026-12-26T20:00:00+00:00"
        reset = "2026-12-26T22:11:00+00:00"
        next_day = "2026-12-27T22:11:00+00:00"
        hosts = [
            (host_tz, name, [
                (f"Try again at {date} {clock}.", rolled, reset),
                (f"Try again at {date} {clock}.", split, reset),
                (f"Try again at {clock}.", rolled, reset),
                (f"Try again at {clock}.", split, reset),
                (f"Try again at {clock}.", reset, next_day),
                # A slash after the time is not a zone unless one goes by that name.
                (f"Try again at {clock} and/or upgrade.", split, reset),
            ])
            for host_tz, name, date, clock in (
                ("UTC", "UTC", "Dec 26th, 2026", "10:11 PM"),
                ("Asia/Taipei", "CST", "Dec 27th, 2026", "6:11 AM"),
            )
        ]
        # The offset is the one in force at the reset, not the one in force now:
        # New York leaves daylight saving time on 2026-11-01.
        hosts.append(("America/New_York", None, [
            ("Try again at Nov 3rd, 2026 6:11 AM.", "2026-10-30T12:00:00+00:00", "2026-11-03T11:11:00+00:00"),
        ]))
        for host_tz, name, cases in hosts:
            with self.subTest(host_tz=host_tz):
                name = name or datetime.now(ZoneInfo(host_tz)).strftime("%Z")
                child = subprocess.run(
                    [sys.executable, "-c", program, name, json.dumps([case[:2] for case in cases])],
                    cwd=THIS_DIR, env={**os.environ, "TZ": host_tz},
                    capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertEqual(
                    list(zip([case[:2] for case in cases], child.stdout.splitlines(), strict=True)),
                    [(case[:2], case[2]) for case in cases],
                )

    def test_explicit_quota_reset_zone_ignores_the_host_timezone(self) -> None:
        """Rerun the explicit-zone cases in a child process per host timezone."""
        # The child sets TZ for itself only, and proves it took effect.
        program = (
            "import sys, time, unittest\n"
            "if time.strftime('%z') != sys.argv[1]: sys.exit('host timezone not applied: ' + time.strftime('%z'))\n"
            "unittest.main(module='test_worker_failure_policy', argv=['host-timezone', *sys.argv[2:]])\n"
        )
        cases = [f"{type(self).__name__}.{name}" for name in (
            "test_quota_dated_resets_preserve_session_codex_and_stale_hints",
            "test_claude_weekly_limit_reset_at_year_boundary",
            "test_claude_weekly_limit_poll_fences_only_its_account_with_capped_probe",
        )]
        for host_tz, offset in (("UTC", "+0000"), ("Asia/Taipei", "+0800")):
            with self.subTest(host_tz=host_tz):
                child = subprocess.run(
                    [sys.executable, "-c", program, offset, *cases],
                    cwd=THIS_DIR, env={**os.environ, "TZ": host_tz},
                    capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                self.assertIn(f"Ran {len(cases)} tests", child.stderr)

    def test_real_copilot_no_quota_classified_as_quota_terminal(self) -> None:
        """Real Copilot no quota error must classify as quota_terminal."""
        worker = {"provider": "copilot"}
        res = worker_failure_policy.classify_worker_failure(self.config, worker, "402 You have no quota")
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_real_helper_free_tier_quota_classified_as_quota_terminal(self) -> None:
        """Real Helper OAuth free tier quota exceeded must classify as quota_terminal."""
        worker = {"provider": "helper"}
        res = worker_failure_policy.classify_worker_failure(
            self.config, worker, "[API Error: Helper OAuth free tier quota exceeded.]"
        )
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

    def test_generic_provider_quota_exceeded_still_pauses_dispatch(self) -> None:
        """Generic provider 'quota exceeded' must classify as quota_terminal and pause dispatch."""
        worker = {"provider": "claude", "task_id": "TASK-GENERIC-1", "run_id": "run-gen-1"}
        reason = "API Error: quota exceeded for current billing cycle"
        res = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(res.get("kind"), "quota_terminal")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

        state: dict[str, Any] = {}
        paused = worker_failure_policy.mark_provider_dispatch_paused(
            self.config,
            state,
            "claude",
            reason,
            failure_kind="quota_terminal",
            pause_kind="quota_terminal",
            worker=worker,
        )
        self.assertTrue(paused)
        self.assertIn("claude", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))

    def test_cloud_run_source_diff_and_quota_error_does_not_pause_dispatch(self) -> None:
        """Cloud Run quota error in diff or source must classify as terminal, not pause dispatch."""
        for phrase in (
            "Cloud Run API quota exceeded",
            "429 Quota exceeded for quota metric 'Cloud Run API quota exceeded'",
            "ResourceExhausted: 429 Quota exceeded for quota metric 'run.googleapis.com/requests'",
        ):
            worker = {"provider": "codex", "task_id": "TASK-CR-1", "run_id": "run-cr-1"}
            res = worker_failure_policy.classify_worker_failure(self.config, worker, phrase)
            self.assertEqual(res.get("kind"), "terminal", f"Failed for phrase: {phrase}")
            self.assertFalse(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))

            state: dict[str, Any] = {}
            paused = worker_failure_policy.mark_provider_dispatch_paused(
                self.config,
                state,
                "codex",
                phrase,
                failure_kind="terminal",
                pause_kind="terminal",
                worker=worker,
            )
            self.assertFalse(paused)
            self.assertNotIn("codex", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))

    def test_runner_status_file_completed_while_state_worker_running_does_not_pause_or_fail(self) -> None:
        """Worker with on-disk runner status completed must not detect failure or pause dispatch even if log has quota."""
        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = Path(tmpdir) / "runner_status.json"
            status_path.write_text('{"status": "completed", "exit_code": 0}', encoding="utf-8")
            log_path = Path(tmpdir) / "worker.log"
            log_path.write_text("ERROR: You've hit your usage limit. Try again at 7:00 PM.\n", encoding="utf-8")

            worker = {
                "run_id": "run-runner-snap",
                "task_id": "TASK-SNAP",
                "provider": "codex",
                "status": "running",
                "runner_status_path": str(status_path),
                "log_path": str(log_path),
            }
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))

            state: dict[str, Any] = {}
            paused = worker_failure_policy.mark_provider_dispatch_paused(
                self.config,
                state,
                "codex",
                "402 You have no quota",
                failure_kind="quota_terminal",
                pause_kind="quota_terminal",
                worker=worker,
            )
            self.assertFalse(paused)
            self.assertNotIn("codex", state.get("provider_guardrails", {}).get("dispatch_pauses", {}))

    def test_real_cli_quota_fences_account_pool(self) -> None:
        """Real CLI quota error must fence the account pool and establish a cooldown."""
        state: dict[str, Any] = {
            "workers": {
                "run-1": {
                    "run_id": "run-1",
                    "provider": "codex",
                    "agent_id": "codex",
                    "task_id": "TASK-1",
                    "status": "running",
                    "pid": 999999,
                },
                "run-2": {
                    "run_id": "run-2",
                    "provider": "codex2",
                    "agent_id": "codex2",
                    "task_id": "TASK-2",
                    "status": "running",
                    "pid": 999998,
                },
            }
        }
        triggering_worker = state["workers"]["run-1"]
        reason = "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 7:00 PM."

        paused = worker_failure_policy.mark_provider_dispatch_paused(
            self.config,
            state,
            "codex",
            reason,
            task_id="TASK-1",
            worker_run_id="run-1",
            failure_kind="quota_terminal",
            pause_kind="quota_terminal",
            worker=triggering_worker,
        )
        self.assertTrue(paused)
        self.assertIn("codex", state.get("account_pool_runtime", {}))
        self.assertEqual(state["account_pool_runtime"]["codex"]["state"], "cooldown")
        self.assertEqual(state["account_pool_runtime"]["codex"]["effective_concurrency"], 0)

        fenced = worker_failure_policy.fence_account_pool_workers(self.config, state, triggering_worker, reason)
        self.assertEqual(fenced, 1)
        sibling = state["workers"]["run-2"]
        self.assertIn(sibling["status"], {"reassigned", "failed"})
        self.assertIn("codex", str(sibling.get("last_error") or ""))

    def test_real_google_api_core_resource_exhausted_still_classified_as_capacity(self) -> None:
        """Generic ResourceExhausted (non-Cloud Run) must be classified as capacity_retryable, not swallowed."""
        worker = {"provider": "gemini"}
        reason = "google.api_core.exceptions.ResourceExhausted: 429 Resource has been exhausted (e.g. check quota)."
        res = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
        self.assertEqual(res.get("kind"), "capacity_retryable")
        self.assertTrue(worker_failure_policy.should_pause_dispatch_for_failure_kind(res.get("kind")))


class AgyGateQuotaRefusalTests(unittest.TestCase):
    """agy's admission gate refuses a launch with one line and exit 75, before any model runs.

    Observed 2026-12-22 on antigravity-20261222T143857Z-9dca3041, where it was
    recorded as no progress. Cooldown, runtime state, logs and processes are all
    isolated; the queue, adapter, poll, pause writer and admission code is real.
    """

    LINE = "Model quota exhausted for gemini group"
    PAUSE_SECONDS = 900

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        antigravity = {
            "cli": "agy",
            "model_rotation": {
                "enabled": True,
                "primary_model": "gemini-pro-orchestrator",
                "fallback_model": "claude-opus-5-5-high",
            },
            "model_policy": {
                "standard_model": "gemini-pro-orchestrator",
                "high_risk_model": "gemini-pro-orchestrator",
            },
        }
        # The live shape: aliases of one provider/account, plus a second account.
        self.config: dict[str, Any] = {
            "paths": {
                "activity_log": str(self.root / "activity.jsonl"),
                "status_file": str(self.root / "ai-status.json"),
            },
            "schema": {
                "tasks_path": "tasks", "task_id_field": "id", "assignee_field": "owner", "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {"owned_statuses": ["todo", "in_progress"], "active_worker_statuses": ["running"]},
            "worker_reassignment": {"enabled": False},
            "provider_guardrails": {"quota_terminal_pause_seconds": self.PAUSE_SECONDS},
            "providers": {
                "antigravity": {"antigravity": dict(antigravity), "quota_group": "antigravity_main"},
                "antigravity2": {"antigravity": dict(antigravity), "quota_group": "antigravity_secondary"},
                "codex": {},
            },
            "agents": {
                name: {
                    "id": name, "display_name": name.capitalize(), "provider": provider,
                    "adapter": "antigravity", "account_pool": pool,
                }
                for name, provider, pool in (
                    ("antigravity", "antigravity", "antigravity_main"),
                    ("antigravity3", "antigravity", "antigravity_main"),
                    ("antigravity2", "antigravity2", "antigravity_secondary"),
                )
            },
            "account_pools": {
                "antigravity_main": {"enabled": True, "max_concurrent": 5},
                "antigravity_secondary": {"enabled": True, "max_concurrent": 1},
            },
        }
        self.state: dict[str, Any] = {"workers": {}, "queue": {"events": {}}}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.runs = 0
        self.clock = datetime(2026, 12, 22, 14, 39, tzinfo=UTC)
        case = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return case.clock.astimezone(tz)

        rotation = supervisor.model_rotation
        for patcher in (
            mock.patch.object(rotation, "_STATE_PATH", self.root / "cooldown.json"),
            mock.patch.object(rotation, "_LEGACY_STATE_PATH", self.root / "legacy.json"),
            mock.patch.object(rotation, "_now", side_effect=lambda now=None: now or self.clock),
            mock.patch.object(supervisor, "datetime", Clock),
            mock.patch.object(supervisor, "utc_now", side_effect=lambda: self.clock.isoformat().replace("+00:00", "Z")),
            mock.patch.object(supervisor, "load_approval_state", return_value={}),
            mock.patch.object(supervisor, "load_status", side_effect=lambda *_: {"tasks": list(self.tasks.values())}),
            mock.patch.object(supervisor, "pid_is_alive", return_value=False),
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "provider_auth_identity_hash", return_value=None),
            mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
            mock.patch.object(supervisor, "preserve_dead_worker_worktree"),
            mock.patch.object(supervisor, "observe_worker_worktree_activity", return_value=False),
            mock.patch.object(supervisor, "write_failure_evidence", return_value=None),
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
            mock.patch.object(supervisor, "sync_dispatched_task_status"),
            mock.patch.object(supervisor, "save_runtime_state"),
            mock.patch.object(supervisor, "console_log"),
            mock.patch("adapters.antigravity.configured_provider_binary", return_value="/usr/bin/agy"),
            mock.patch("adapters.antigravity._auth_ready", return_value=True),
            mock.patch("adapters.antigravity.delivery_workspace_root", return_value=self.root),
            mock.patch("adapters.base.new_runtime_id", side_effect=self._next_run_id),
            mock.patch("adapters.base.runtime_log_path", side_effect=lambda *_: self.root / f"run-{self.runs}.log"),
            mock.patch("adapters.base.worker_runtime_paths", side_effect=self._runtime_paths),
            mock.patch("adapters.base.spawn_background_process", side_effect=lambda *_, **kw: (mock.Mock(pid=999999), kw["log_path"])),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _next_run_id(self, *_: Any) -> str:
        self.runs += 1
        return f"run-{self.runs}"

    def _runtime_paths(self, _config: Any, run_id: str) -> dict[str, Path]:
        return {
            "status_path": self.root / "status" / f"{run_id}.json",
            "heartbeat_path": self.root / "heartbeats" / f"{run_id}.json",
        }

    def _dispatch(self, agent: str, task_id: str) -> dict[str, Any] | None:
        """One queued wake through the real queue; the launched worker, or None if refused."""
        previous = next((w for w in reversed(self.state["workers"].values()) if w["task_id"] == task_id), None)
        task = self.tasks.setdefault(task_id, {
            "id": task_id, "status": "in_progress", "owner": agent.capitalize(), "reviewer": "Codex", "depends_on": [],
        })
        if previous:
            # Only the pause may refuse the relaunch, not a missing retry decision.
            task["supervisor_retry"] = previous["run_id"]
        event = {
            "event_id": f"evt-{len(self.state['queue']['events']) + 1}", "task_id": task_id, "target_agent": agent,
            "target_display_name": agent.capitalize(), "provider": self.config["agents"][agent]["provider"],
            "reason": "owned_in_progress_dispatch", "message": "wake", "created_at": self.clock.isoformat(),
        }
        request = DeliveryRequest(
            agent_id=agent, provider=event["provider"], delivery_mode="antigravity", task_id=task_id,
            message="wake", reason=event["reason"], metadata={"task": dict(task)},
        )
        before = set(self.state["workers"])
        with (
            mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
            mock.patch.object(supervisor, "build_request", return_value=request),
        ):
            supervisor.process_queue(self.config, self.state, {})
        launched = set(self.state["workers"]) - before
        return self.state["workers"][launched.pop()] if launched else None

    def _finish(self, worker: dict[str, Any], text: str, exit_code: int = 75) -> dict[str, Any]:
        """Leave the receipts the runner and agy_session leave, then poll."""
        Path(worker["log_path"]).write_text(text, encoding="utf-8")
        marker = self._runtime_paths(None, worker["run_id"])["status_path"]
        marker.parent.mkdir(exist_ok=True)
        status = "completed" if exit_code == 0 else "failed"
        marker.write_text(json.dumps({"status": status, "exit_code": exit_code, "signal": None}), encoding="utf-8")
        Path(f"{marker}.agy.json").write_text(
            json.dumps({"transport": "agy_stream_json", "status": status, "cli_exit_code": exit_code}), encoding="utf-8"
        )
        supervisor.poll_workers(self.config, self.state, provider_report={})
        return self.state["workers"][worker["run_id"]]

    def _cooldowns(self, provider: str = "antigravity") -> dict[str, Any]:
        rotation = supervisor.model_rotation
        entry = rotation._load().get(rotation.cooldown_scope(self.config, provider), {})
        return {pool: entry.get(f"{pool}_until") for pool in rotation.POOLS}

    def _failure_kind(self, worker: dict[str, Any]) -> str:
        streaks = self.state["provider_guardrails"]["task_failure_streaks"]
        return next(r["last_failure_kind"] for r in streaks.values() if r["failure_id"] == worker["run_id"])

    @staticmethod
    def _pool(worker: dict[str, Any]) -> str | None:
        return supervisor.model_rotation.worker_dispatched_pool(worker)

    def test_gate_refusals_pause_the_shared_account_until_expiry_across_polls(self) -> None:
        until = "2026-12-22T14:54:00Z"
        first = self._dispatch("antigravity", "T-1")
        self.assertEqual(self._pool(first), "gemini")
        self.assertEqual(self._finish(first, self.LINE + "\n")["status"], "failed")
        self.assertEqual(self._failure_kind(first), "quota_terminal")
        self.assertEqual(self._cooldowns(), {"gemini": until, "claude": None})

        # An alias on the same account does not go back to the exhausted pool.
        second = self._dispatch("antigravity3", "T-2")
        self.assertEqual(self._pool(second), "claude")
        self._finish(second, "Model quota exhausted for partner group\n")
        self.assertEqual(self._failure_kind(second), "quota_terminal")
        self.assertEqual(self._cooldowns(), {"gemini": until, "claude": until})
        pause = supervisor.current_provider_dispatch_pause(self.state, "antigravity", self.config)
        self.assertEqual((pause["pause_kind"], pause["blocked_until"]), ("quota_terminal", until))

        for elapsed in (0, 1, 450, self.PAUSE_SECONDS - 1):
            with self.subTest(elapsed=elapsed):
                self.clock = datetime(2026, 12, 22, 14, 39, tzinfo=UTC) + timedelta(seconds=elapsed)
                supervisor.poll_workers(self.config, self.state, provider_report={})
                self.assertIsNone(self._dispatch("antigravity", "T-1"))
                self.assertIsNone(self._dispatch("antigravity3", "T-2"))
                self.assertEqual(self._cooldowns(), {"gemini": until, "claude": until})
        self.assertEqual(self.runs, 2)

        # The other account never noticed.
        other = self._dispatch("antigravity2", "T-3")
        self.assertEqual(self._pool(other), "gemini")
        self.assertEqual(self._cooldowns("antigravity2"), {"gemini": None, "claude": None})

        self.clock = datetime(2026, 12, 22, 14, 54, tzinfo=UTC)
        supervisor.poll_workers(self.config, self.state, provider_report={})
        recovered = self._dispatch("antigravity", "T-1")
        self.assertEqual(self._pool(recovered), "gemini")

    def test_partner_refusal_leaves_the_gemini_pool_and_its_workers_alone(self) -> None:
        gemini = self._dispatch("antigravity", "T-1")
        partner = self._dispatch("antigravity3", "T-2")
        partner["metadata"][supervisor.model_rotation.WORKER_POOL_KEY] = "claude"
        same_pool = self._dispatch("antigravity3", "T-3")
        same_pool["metadata"][supervisor.model_rotation.WORKER_POOL_KEY] = "claude"
        with (
            mock.patch.object(worker_failure_policy, "worker_writers_are_alive", return_value=True),
            mock.patch.object(worker_failure_policy, "terminate_worker_writers") as terminate,
        ):
            worker_failure_policy.fence_account_pool_workers(
                self.config, self.state, partner, "Model quota exhausted for partner group")
            self.assertEqual([call.args[0]["run_id"] for call in terminate.call_args_list], [same_pool["run_id"]])
            self.assertNotIn("pending_fence", gemini)
            terminate.reset_mock()
            # The existing account banners still fence every sibling.
            worker_failure_policy.fence_account_pool_workers(
                self.config, self.state, partner, "Individual quota reached. Resets in 1h.")
            self.assertEqual(terminate.call_count, 2)
        worker_failure_policy.mark_provider_dispatch_paused(
            self.config, self.state, "antigravity", "Model quota exhausted for partner group",
            failure_kind="quota_terminal", worker=partner, worker_run_id=partner["run_id"])
        self.assertIsNone(self._cooldowns()["gemini"])
        self.assertIsNotNone(self._cooldowns()["claude"])
        self.assertFalse(supervisor.provider_dispatch_paused(self.config, self.state, "antigravity"))

    def test_family_names_the_pool_only_when_dispatch_recorded_none(self) -> None:
        for family, recorded, cooled in (
            ("gemini", None, "gemini"), ("partner", None, "claude"), ("partner", "claude", "claude"),
        ):
            with self.subTest(family=family, recorded=recorded):
                supervisor.model_rotation._STATE_PATH.unlink(missing_ok=True)
                worker = {"run_id": f"{family}-{recorded}", "provider": "antigravity", "agent_id": "antigravity",
                          "antigravity_model_pool": recorded}
                self.assertFalse(worker_failure_policy.mark_provider_dispatch_paused(
                    self.config, self.state, "antigravity", f"Model quota exhausted for {family} group",
                    failure_kind="quota_terminal", worker=worker, worker_run_id=worker["run_id"]))
                self.assertEqual([pool for pool, until in self._cooldowns().items() if until], [cooled])

    def test_unknown_group_pauses_the_provider_without_naming_a_pool(self) -> None:
        sibling = self._dispatch("antigravity3", "T-2")
        worker = self._dispatch("antigravity", "T-1")
        with (
            mock.patch.object(supervisor, "pid_is_alive", return_value=True),
            mock.patch.object(worker_failure_policy, "terminate_worker_writers") as terminate,
        ):
            self.assertEqual(worker_failure_policy.fence_account_pool_workers(
                self.config, self.state, worker, "Model quota exhausted for unknown group"), 0)
            terminate.assert_not_called()
        self.assertNotIn("pending_fence", sibling)
        self._finish(worker, "Model quota exhausted for unknown group\n")
        self.assertEqual(self._failure_kind(worker), "quota_terminal")
        self.assertEqual(self._cooldowns(), {"gemini": None, "claude": None})
        self.assertIsNone(self._dispatch("antigravity", "T-1"))
        self.assertFalse(supervisor.provider_dispatch_paused(self.config, self.state, "antigravity2"))
        self.clock += timedelta(seconds=self.PAUSE_SECONDS)
        self.assertFalse(supervisor.provider_dispatch_paused(self.config, self.state, "antigravity"))

    def test_quoted_or_foreign_line_never_pauses(self) -> None:
        for label, text, exit_code in (
            ("beside other output", f"running tests\n{self.LINE}\n", 1),
            ("inside a sentence", f"AssertionError: expected {self.LINE}\n", 1),
            ("extra words", f"{self.LINE}s today\n", 75),
            ("other family", "Model quota exhausted for claude group\n", 75),
            ("stream event", json.dumps({"event": "step_update", "step_update": {"text": self.LINE}}) + "\n", 1),
            ("clean exit", self.LINE + "\n", 0),
        ):
            with self.subTest(label):
                worker = self._dispatch("antigravity", f"T-{label.replace(' ', '-')}")
                self._finish(worker, text, exit_code)
                self.assertEqual(worker["status"], "failed")
                self.assertNotEqual(self._failure_kind(worker), "quota_terminal")
                self.assertEqual(self._cooldowns(), {"gemini": None, "claude": None})
                self.assertFalse(supervisor.provider_dispatch_paused(self.config, self.state, "antigravity"))
        log = self.root / "codex.log"
        log.write_text(self.LINE + "\n", encoding="utf-8")
        for provider in ("codex", "claude", "gemini", "pi"):
            with self.subTest(provider=provider):
                foreign = {"provider": provider, "log_path": str(log), "runner_status": "failed", "exit_code": 75}
                self.assertIsNone(worker_failure_policy.detect_worker_failure(foreign))
                self.assertEqual(
                    worker_failure_policy.classify_worker_failure(self.config, foreign, self.LINE)["kind"], "terminal")


class OwnerProviderPreferenceTests(unittest.TestCase):
    """The owner lane has to be able to prefer a provider, not just the idlest one.

    Load balancing answers "who is least busy"; it cannot answer "who should
    implement". On the live board the two disagree constantly: an Antigravity
    lane holding nine open tasks with an idle worker slot always sorted behind a
    Codex lane holding one, so implementation work kept landing on the lane that
    is meant to integrate and deploy it. Reordering `owner_fallbacks` cannot fix
    that either -- order is only consulted after load, so it decides ties and
    nothing else.
    """

    PREFERENCE = {
        "enabled": True,
        "preferred_providers": ["antigravity", "claude"],
        "task_classes": ["implementation", "remediation", "documentation"],
    }
    POOL = ["Codex", "Antigravity", "Claude"]

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        # `agent_dispatch_loads` reads the real event queue; an empty one keeps
        # "pending delivery" a measured zero rather than an unreadable path.
        (self.root / "event_queue.jsonl").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _config(self, preference: dict[str, Any] | None = "default") -> dict[str, Any]:
        config: dict[str, Any] = {
            "paths": {
                "event_queue": str(self.root / "event_queue.jsonl"),
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "activity.jsonl"),
            },
            "providers": {
                "antigravity": {"delivery_mode": "antigravity"},
                # The alias the live fleet actually runs: a distinct provider key
                # whose delivery mode is still the agy adapter.
                "antigravity2": {"delivery_mode": "antigravity"},
                "claude": {"delivery_mode": "claude_cli"},
                "codex": {
                    "delivery_mode": "codex",
                    "codex": {"codex_home": str(self.root / "codex-home")},
                },
            },
            "agents": {
                "antigravity": {
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                },
                "antigravity2": {
                    "display_name": "Antigravity2",
                    "provider": "antigravity2",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                },
                "claude": {
                    "display_name": "Claude",
                    "provider": "claude",
                    "adapter": "claude_cli",
                    "account_pool": "claude_main",
                },
                "codex": {
                    "display_name": "Codex",
                    "provider": "codex",
                    "adapter": "codex",
                    "account_pool": "codex_bjoe",
                },
                "antigravity_slot_1": {
                    "display_name": "antigravity_slot_1",
                    "provider": "antigravity",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                    "dispatch_slot_for_pool": "antigravity_main",
                },
                "antigravity_slot_2": {
                    "display_name": "antigravity_slot_2",
                    "provider": "antigravity",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                    "dispatch_slot_for_pool": "antigravity_main",
                },
                "claude_slot_1": {
                    "display_name": "claude_slot_1",
                    "provider": "claude",
                    "adapter": "claude_cli",
                    "account_pool": "claude_main",
                    "dispatch_slot_for_pool": "claude_main",
                },
                "codex_slot_1": {
                    "display_name": "codex_slot_1",
                    "provider": "codex",
                    "adapter": "codex",
                    "account_pool": "codex_bjoe",
                    "dispatch_slot_for_pool": "codex_bjoe",
                },
            },
            "account_pools": {
                "antigravity_main": {"enabled": True, "max_concurrent": 2},
                "claude_main": {"enabled": True, "max_concurrent": 1},
                "codex_bjoe": {"enabled": True, "max_concurrent": 1},
            },
            "ready_dispatcher": {},
        }
        if preference == "default":
            preference = dict(self.PREFERENCE)
        if preference is not None:
            config["ready_dispatcher"]["owner_provider_preference"] = preference
        return config

    @staticmethod
    def _status(counts: dict[str, int]) -> dict[str, Any]:
        tasks: list[dict[str, Any]] = []
        for owner, count in counts.items():
            tasks.extend(
                {"id": f"T-{owner}-{index}", "status": "in_progress", "owner": owner}
                for index in range(count)
            )
        return {"tasks": tasks}

    #: The account pool each fixture slot belongs to. A live worker record
    #: captures this at dispatch time (`supervisor.record_worker` stores
    #: `agent_quota_group_id`), and pool accounting reads it, so a fixture that
    #: omitted it would under-report every shared pool.
    POOL_OF_SLOT = {
        "antigravity_slot_1": "antigravity_main",
        "antigravity_slot_2": "antigravity_main",
        "claude_slot_1": "claude_main",
        "codex_slot_1": "codex_bjoe",
    }

    @classmethod
    def _state(cls, busy_slots: dict[str, str] | None = None) -> dict[str, Any]:
        workers = {
            f"run-{index}": {
                "status": "running",
                "agent_id": slot_id,
                "logical_agent_id": logical_id,
                "quota_group": cls.POOL_OF_SLOT.get(slot_id, ""),
                "task_id": f"T-BUSY-{index}",
                "request_snapshot": {"reason": "owned_ready_dispatch"},
            }
            for index, (slot_id, logical_id) in enumerate(sorted((busy_slots or {}).items()))
        }
        return {"workers": workers, "queue": {"events": {}}, "provider_guardrails": {"dispatch_pauses": {}}}

    # A task the preference is allowed to act on, and a load picture where load
    # balancing on its own would pick Codex.
    TASK = {"id": "T-1", "status": "todo", "task_class": "implementation"}
    LOAD = {"Antigravity": 9, "Claude": 7, "Codex": 1}

    def _select(self, config: dict[str, Any], **kwargs: Any) -> str | None:
        params: dict[str, Any] = {
            "exclude": set(),
            "state": self._state(),
            "task": dict(self.TASK),
            "status": self._status(self.LOAD),
            "role": "owner",
        }
        params.update(kwargs)
        pool = params.pop("pool", self.POOL)
        return worker_failure_policy.first_viable_agent(config, pool, **params)

    def test_busier_preferred_owner_with_a_free_slot_beats_idle_codex(self) -> None:
        """The whole point: open task count is not capacity."""
        self.assertEqual(self._select(self._config()), "Claude")

    def test_preferred_group_keeps_its_own_load_balancing(self) -> None:
        chosen = self._select(
            self._config(),
            pool=["Antigravity", "Claude"],
            status=self._status({"Antigravity": 9, "Claude": 2}),
        )
        self.assertEqual(chosen, "Claude")

    def test_saturated_preferred_group_falls_back_to_codex(self) -> None:
        """Every preferred slot is running, so the preference has nothing to offer."""
        state = self._state(
            {
                "antigravity_slot_1": "antigravity",
                "antigravity_slot_2": "antigravity",
                "claude_slot_1": "claude",
            }
        )
        self.assertEqual(self._select(self._config(), state=state), "Codex")

    def test_partially_loaded_preferred_lane_is_still_preferred(self) -> None:
        """One of two Antigravity slots is busy; the other can start work now."""
        state = self._state({"antigravity_slot_1": "antigravity", "claude_slot_1": "claude"})
        self.assertEqual(self._select(self._config(), state=state), "Antigravity")

    def test_provider_alias_is_resolved_through_config_not_agent_names(self) -> None:
        """Antigravity2 runs on the `antigravity2` provider key, not `antigravity`."""
        chosen = self._select(
            self._config(),
            pool=["Codex", "Antigravity2"],
            status=self._status({"Antigravity2": 9, "Codex": 1}),
        )
        self.assertEqual(chosen, "Antigravity2")

    def test_reviewer_selection_is_untouched(self) -> None:
        self.assertEqual(self._select(self._config(), role="reviewer"), "Codex")

    def test_deployment_task_classes_keep_their_owner_rules(self) -> None:
        for task_class in ("runtime_release", "rollout", "sidecar"):
            with self.subTest(task_class=task_class):
                task = {"id": "T-2", "status": "todo", "task_class": task_class}
                self.assertEqual(self._select(self._config(), task=task), "Codex")

    def test_task_without_a_class_is_not_assumed_to_be_implementation(self) -> None:
        self.assertEqual(self._select(self._config(), task={"id": "T-3", "status": "todo"}), "Codex")

    def test_human_gate_and_non_dispatchable_tasks_are_out_of_scope(self) -> None:
        for task in (
            {"id": "T-4", "status": "blocked", "task_class": "human_gate"},
            {"id": "T-5", "status": "todo", "task_class": "implementation", "non_dispatchable": True},
        ):
            with self.subTest(task=task["id"]):
                # A human gate is never dispatchable at all, so no owner is viable.
                self.assertIn(self._select(self._config(), task=task), {None, "Codex"})

    def test_frozen_closeout_ordering_is_completely_unchanged(self) -> None:
        """An approved head is not an implementation-lane question.

        The task class is still eligible and the preferred lane still has a free
        slot -- the only difference is that this owner already wrote the commit
        under review. Preferring a different lane here would hand somebody
        else's frozen head to an agent that must not touch it, so the answer
        must be exactly what the selector produced before the preference
        existed: the least loaded viable candidate.
        """
        for label, overrides in (
            ("review_approved", {"status": "review_approved"}),
            ("approved_head", {"status": "in_progress", "approved_head": "a" * 40}),
            ("merge_route", {"status": "in_progress", "merge_route": {"route": "queued"}}),
        ):
            with self.subTest(label=label):
                task = dict(self.TASK, **overrides)
                self.assertEqual(self._select(self._config(), task=task), "Codex")
                self.assertEqual(
                    self._select(self._config(preference=None), task=task), "Codex"
                )

    def test_frozen_closeout_detection_reads_the_configured_finalize_statuses(self) -> None:
        config = self._config()
        config["ready_dispatcher"]["finalize_statuses"] = ["ready_to_merge"]
        frozen = worker_failure_policy.task_closeout_owner_is_frozen
        self.assertTrue(frozen(config, {"status": "ready_to_merge"}))
        # Always frozen, however the fleet spells its own finalize statuses.
        self.assertTrue(frozen(config, {"status": "review_approved"}))
        self.assertFalse(frozen(config, {"status": "in_progress"}))
        self.assertFalse(frozen(config, {"status": "todo"}))
        self.assertFalse(frozen(config, {}))

    def test_ordinary_owned_work_is_not_frozen_by_the_new_guard(self) -> None:
        """The guard must not freeze the normal, un-approved owner fallback."""
        applies = worker_failure_policy.owner_preference_applies_to_task
        for task_status in ("todo", "in_progress", "blocked", "review"):
            with self.subTest(status=task_status):
                self.assertTrue(applies(self._config(), dict(self.TASK, status=task_status), "owner"))
        for task_status in ("todo", "in_progress"):
            with self.subTest(select=task_status):
                task = dict(self.TASK, status=task_status)
                self.assertEqual(self._select(self._config(), task=task), "Claude")

    def test_unconfigured_preference_reproduces_load_balancing(self) -> None:
        self.assertEqual(self._select(self._config(preference=None)), "Codex")

    def test_disabled_preference_reproduces_load_balancing(self) -> None:
        preference = dict(self.PREFERENCE, enabled=False)
        self.assertEqual(self._select(self._config(preference=preference)), "Codex")

    def test_missing_runtime_state_never_claims_capacity(self) -> None:
        """No state means no capacity evidence, so the preference stays out of it."""
        self.assertEqual(self._select(self._config(), state=None), "Codex")

    def test_unreadable_event_queue_never_claims_capacity(self) -> None:
        config = self._config()
        config["paths"].pop("event_queue")
        self.assertEqual(self._select(config), "Codex")

    def test_paused_preferred_agents_are_excluded_before_the_preference(self) -> None:
        state = self._state()
        state["provider_guardrails"]["dispatch_pauses"] = {
            provider: {
                "provider": provider,
                "blocked_until": "2099-01-01T00:00:00Z",
                "reason": f"{provider} usage limit reached",
            }
            for provider in ("antigravity", "claude")
        }
        self.assertEqual(self._select(self._config(), state=state), "Codex")

    def test_excluded_owners_stay_excluded_however_preferred(self) -> None:
        chosen = self._select(self._config(), exclude={"Antigravity", "Claude"})
        self.assertEqual(chosen, "Codex")

    def test_account_pool_exclusion_still_wins_over_the_preference(self) -> None:
        chosen = self._select(self._config(), exclude_pools={"antigravity_main", "claude_main"})
        self.assertEqual(chosen, "Codex")

    def test_single_candidate_checks_still_skip_load_and_preference(self) -> None:
        """A one-name list asks "can this agent take it?" and must stay that cheap."""
        config = self._config()
        with mock.patch.object(
            worker_failure_policy,
            "dispatch_slot_loads",
            side_effect=AssertionError("must not probe capacity"),
        ):
            self.assertEqual(self._select(config, pool=["Codex"]), "Codex")
            self.assertEqual(self._select(config, pool=self.POOL, balance_load=False), "Codex")

    def test_settings_defaults_leave_the_preference_inert(self) -> None:
        settings = worker_failure_policy.owner_provider_preference_settings({})
        self.assertEqual(settings["preferred_providers"], [])
        self.assertEqual(
            settings["task_classes"],
            ["implementation", "remediation", "documentation"],
        )
        self.assertIs(settings["enabled"], True)
        self.assertEqual(worker_failure_policy.preferred_owner_provider_ids({}), set())

    def test_provider_identity_covers_provider_key_and_adapter(self) -> None:
        config = self._config()
        self.assertEqual(
            worker_failure_policy.agent_provider_identity_ids(config, "Antigravity2"),
            {"antigravity", "antigravity2"},
        )
        self.assertEqual(
            worker_failure_policy.agent_provider_identity_ids(config, "Claude"),
            {"claude", "claude_cli"},
        )
        self.assertEqual(
            worker_failure_policy.agent_provider_identity_ids(config, "Codex"),
            {"codex"},
        )


class OwnerPreferenceSharedPoolCapacityTests(unittest.TestCase):
    """A logical agent's own load does not describe the account behind it.

    Antigravity, Antigravity2 and Antigravity3 are three ownership roles on one
    real account with one five-slot budget. The preference asked only
    `agent_dispatch_loads[<this agent>] < agent_dispatch_capacity(<this
    agent>)`, and neither side of that comparison can see the other two
    aliases: with all five slots claimed by undelivered Antigravity2 events,
    Antigravity and Antigravity3 each measured a load of zero, took rank 0, and
    outranked a candidate that genuinely had somewhere to run. The result is a
    queue that no one can start, in front of a lane that was idle.
    """

    PREFERENCE = {
        "enabled": True,
        "preferred_providers": ["antigravity"],
        "task_classes": ["implementation", "remediation", "documentation"],
    }
    POOL = ["Antigravity", "Antigravity3", "Codex"]
    TASK = {"id": "T-1", "status": "todo", "task_class": "implementation"}
    #: Load balancing alone would answer Codex, so any other answer is the
    #: preference speaking.
    LOAD = {"Antigravity": 9, "Antigravity3": 9, "Codex": 1}
    SLOT_LIMIT = 5

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.queue_path = self.root / "event_queue.jsonl"
        self.queue_path.write_text("", encoding="utf-8")
        (self.root / "ai-status.json").write_text('{"tasks": []}', encoding="utf-8")
        # These account-pool tests have no Git repository. Confirm only the
        # workspace half here; native fleet tests exercise it with real leases.
        takeover = mock.patch.object(worker_workspace, "worker_workspace_lease_refusal", return_value=None)
        takeover.start()
        self.addCleanup(takeover.stop)
        # Supervisor-owned names reach this module through the scope its
        # entrypoints sync; tests that read them directly must sync too.
        worker_failure_policy._sync_supervisor_scope()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _config(self, *, max_concurrent: int | None = SLOT_LIMIT) -> dict[str, Any]:
        agents: dict[str, Any] = {
            "codex": {
                "display_name": "Codex",
                "provider": "codex",
                "adapter": "codex",
                "account_pool": "codex_bjoe",
            },
            "codex_slot_1": {
                "display_name": "codex_slot_1",
                "provider": "codex",
                "adapter": "codex",
                "account_pool": "codex_bjoe",
                "dispatch_slot_for_pool": "codex_bjoe",
            },
        }
        # Three ownership roles, one account, one shared slot set.
        for index, alias in enumerate(("antigravity", "antigravity2", "antigravity3"), start=1):
            agents[alias] = {
                "display_name": f"Antigravity{index if index > 1 else ''}",
                "provider": alias,
                "adapter": "antigravity",
                "account_pool": "agy_main",
            }
        for slot in range(1, self.SLOT_LIMIT + 1):
            agents[f"agy_slot_{slot}"] = {
                "display_name": f"agy_slot_{slot}",
                "provider": "antigravity",
                "adapter": "antigravity",
                "account_pool": "agy_main",
                "dispatch_slot_for_pool": "agy_main",
            }
        pool: dict[str, Any] = {"enabled": True}
        if max_concurrent is not None:
            pool["max_concurrent"] = max_concurrent
        return {
            "paths": {
                "event_queue": str(self.queue_path),
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "activity.jsonl"),
            },
            "providers": {
                "antigravity": {"delivery_mode": "antigravity"},
                "antigravity2": {"delivery_mode": "antigravity"},
                "antigravity3": {"delivery_mode": "antigravity"},
                "codex": {
                    "delivery_mode": "codex",
                    "codex": {"codex_home": str(self.root / "codex-home")},
                },
            },
            "agents": agents,
            "account_pools": {
                "agy_main": pool,
                "codex_bjoe": {"enabled": True, "max_concurrent": 1},
            },
            "ready_dispatcher": {"owner_provider_preference": dict(self.PREFERENCE)},
        }

    def _queue(self, events: list[dict[str, Any]]) -> None:
        # A pending execution wake must still name a current, dispatchable
        # assignment. The native prune drops taskless/stale wakes; they cannot
        # stand in for the five genuinely occupied pool slots under test.
        tasks = [
            {"id": event["task_id"], "status": "todo", "owner": event["target_display_name"]}
            for event in events
        ]
        (self.root / "ai-status.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
        self.queue_path.write_text(
            "".join(f"{json.dumps(event)}\n" for event in events), encoding="utf-8"
        )

    @staticmethod
    def _pending(event_id: str, target: str = "Antigravity2") -> dict[str, Any]:
        return {
            "event_id": event_id,
            "task_id": f"T-QUEUED-{event_id}",
            "target_agent": target,
            "target_display_name": target,
            "provider": "antigravity",
            "reason": "owned_ready_dispatch",
            "message": "queued but not delivered",
        }

    @staticmethod
    def _worker(index: int, *, queue_event_id: str = "") -> dict[str, Any]:
        return {
            "run_id": f"run-{index}",
            "status": "running",
            "agent_id": f"agy_slot_{index}",
            "logical_agent_id": "antigravity2",
            "quota_group": "agy_main",
            "queue_event_id": queue_event_id,
            "task_id": f"T-BUSY-{index}",
            "request_snapshot": {"reason": "owned_ready_dispatch"},
        }

    def _state(self, workers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "workers": {worker["run_id"]: worker for worker in (workers or [])},
            "queue": {"events": {}},
            "provider_guardrails": {"dispatch_pauses": {}},
        }

    def _status(self) -> dict[str, Any]:
        tasks: list[dict[str, Any]] = []
        for owner, count in self.LOAD.items():
            tasks.extend(
                {"id": f"T-{owner}-{index}", "status": "in_progress", "owner": owner}
                for index in range(count)
            )
        return {"tasks": tasks}

    def _select(self, config: dict[str, Any], state: dict[str, Any]) -> str | None:
        return worker_failure_policy.first_viable_agent(
            config,
            list(self.POOL),
            set(),
            state=state,
            task=dict(self.TASK),
            status=self._status(),
            role="owner",
        )

    def test_pool_saturated_by_another_alias_pending_falls_back_to_a_free_lane(self) -> None:
        """The defect, stated as capacity: five queued, zero deliverable."""
        self._queue([self._pending(f"evt-{index}") for index in range(self.SLOT_LIMIT)])
        config = self._config()
        state = self._state()

        # Neither preferred alias has run anything, so per-agent accounting on
        # its own still reports plenty of room ...
        loads = worker_failure_policy.dispatch_slot_loads(config, state)
        self.assertEqual(loads.get("Antigravity"), None)
        self.assertEqual(len(loads.get("Antigravity2") or []), self.SLOT_LIMIT)
        # ... while the account they all share has nothing left.
        usage = worker_failure_policy.dispatch_pool_usage(config, state)
        self.assertEqual(usage.get("agy_main"), self.SLOT_LIMIT)
        for alias in ("Antigravity", "Antigravity3"):
            with self.subTest(alias=alias):
                self.assertFalse(
                    worker_failure_policy.agent_has_free_dispatch_slot(
                        config, alias, loads, state=state, pool_usage=usage
                    )
                )

        self.assertEqual(self._select(config, state), "Codex")

    def test_one_free_slot_in_the_shared_pool_is_still_preferred(self) -> None:
        """The guard withholds the preference on saturation, not in general."""
        self._queue([self._pending(f"evt-{index}") for index in range(self.SLOT_LIMIT - 1)])
        config = self._config()
        state = self._state()

        usage = worker_failure_policy.dispatch_pool_usage(config, state)
        self.assertEqual(usage.get("agy_main"), self.SLOT_LIMIT - 1)
        # Antigravity is the busier of the two preferred aliases by open task
        # count only, which is exactly the bookkeeping the preference overrides.
        self.assertEqual(self._select(config, state), "Antigravity")

    def test_mixed_active_and_pending_never_charge_one_dispatch_twice(self) -> None:
        """A delivered event is still in the queue file while its worker runs.

        Three running workers plus two queued events, one of which is the event
        that started the third worker, is four claims on the pool -- not five.
        Counting it twice would report the pool full and silently disable the
        preference one dispatch early.
        """
        self._queue([self._pending("evt-delivered"), self._pending("evt-waiting")])
        config = self._config()
        state = self._state(
            [
                self._worker(1),
                self._worker(2),
                self._worker(3, queue_event_id="evt-delivered"),
            ]
        )

        usage = worker_failure_policy.dispatch_pool_usage(config, state)
        self.assertEqual(usage.get("agy_main"), 4)
        self.assertEqual(self._select(config, state), "Antigravity")

        # The fifth claim is the one that closes the pool.
        self._queue(
            [self._pending("evt-delivered"), self._pending("evt-waiting"), self._pending("evt-last")]
        )
        self.assertEqual(
            worker_failure_policy.dispatch_pool_usage(config, state).get("agy_main"), 5
        )
        self.assertEqual(self._select(config, state), "Codex")

    def test_the_lower_of_the_two_ceilings_decides(self) -> None:
        """A recovering pool has five slots and permission to use one of them.

        Nothing is running, so the active-only quota check that guards dispatch
        lets every alias through; the single undelivered event is what actually
        consumes the runtime budget.
        """
        self._queue([self._pending("evt-0")])
        config = self._config()
        state = self._state()
        state["account_pool_runtime"] = {
            "agy_main": {"state": "recovering", "effective_concurrency": 1, "generation": 3}
        }

        # Five configured slots, none of them busy: the per-agent ceiling alone
        # would call this lane wide open.
        self.assertEqual(worker_failure_policy.agent_dispatch_capacity(config, "antigravity"), 5)
        self.assertIsNone(
            worker_failure_policy.agent_auto_dispatch_block_reason(config, state, "antigravity")
        )
        self.assertEqual(
            worker_failure_policy.account_pool_effective_concurrency(config, state, "antigravity"), 1
        )
        self.assertEqual(
            worker_failure_policy.dispatch_pool_usage(config, state).get("agy_main"), 1
        )
        self.assertEqual(self._select(config, state), "Codex")

    def test_an_effective_limit_of_zero_is_a_limit_not_an_absence(self) -> None:
        """`if limit and used >= limit` would read 0 as "no ceiling"."""
        import supervisor

        config = self._config()
        state = self._state()
        usage = worker_failure_policy.dispatch_pool_usage(config, state)
        self.assertEqual(usage, {})
        original_limit = supervisor.account_pool_effective_concurrency

        def account_limit(config, state, agent_id, provider_report=None):
            if supervisor.agent_quota_group_id(config, agent_id) == "agy_main":
                return 0
            return original_limit(config, state, agent_id, provider_report)

        with mock.patch.object(
            supervisor, "account_pool_effective_concurrency", side_effect=account_limit
        ):
            self.assertFalse(
                worker_failure_policy.account_pool_has_free_dispatch_slot(
                    config, state, "antigravity", usage
                )
            )
            # Only the recovering account has zero capacity, not every account.
            self.assertEqual(self._select(config, state), "Codex")

    def test_a_pool_with_no_declared_ceiling_keeps_the_previous_behaviour(self) -> None:
        """An unpooled or uncapped configuration is bounded by slots alone."""
        config = self._config(max_concurrent=None)
        state = self._state()

        self.assertIsNone(
            worker_failure_policy.account_pool_effective_concurrency(config, state, "antigravity")
        )
        self.assertEqual(self._select(config, state), "Antigravity")

    def test_unmeasurable_pool_usage_never_claims_capacity(self) -> None:
        """No evidence about the shared account is not evidence of an idle one."""
        config = self._config()
        self.assertIsNone(worker_failure_policy.dispatch_pool_usage(config, None))
        self.assertFalse(
            worker_failure_policy.account_pool_has_free_dispatch_slot(
                config, self._state(), "antigravity", None
            )
        )
        unreadable = self._config()
        unreadable["paths"].pop("event_queue")
        self.assertIsNone(worker_failure_policy.dispatch_pool_usage(unreadable, self._state()))
        self.assertEqual(self._select(unreadable, self._state()), "Codex")

    def test_a_configured_queue_path_pointing_at_nothing_is_not_an_empty_queue(self) -> None:
        """A set path is not a read queue.

        `load_jsonl` returns [] for a file that does not exist, so resolving the
        configured path proves only that an operator wrote it down. A pool whose
        pending events cannot be counted has to rank as unmeasured; reporting
        zero would hand rank 0 to whichever lane the queue was hiding.
        """
        config = self._config()
        state = self._state()
        self.queue_path.unlink()

        # The path is still configured and still resolvable ...
        self.assertEqual(
            worker_failure_policy.config_path(config, "event_queue"), self.queue_path
        )
        # ... and the queue reader is happy to call that zero pending events.
        import supervisor

        self.assertEqual(supervisor.queued_quota_group_counts(config, state), {})
        # The preference must not be built on that zero.
        self.assertIsNone(worker_failure_policy.dispatch_pool_usage(config, state))
        self.assertEqual(self._select(config, state), "Codex")

    def test_a_queue_that_cannot_be_read_is_not_an_empty_queue(self) -> None:
        """The same conclusion when the path exists but the bytes are refused."""
        config = self._config()
        state = self._state()

        # A path that is not a file at all: deterministic for every uid.
        self.queue_path.unlink()
        self.queue_path.mkdir()
        self.assertIsNone(worker_failure_policy.dispatch_pool_usage(config, state))
        self.assertEqual(self._select(config, state), "Codex")
        self.queue_path.rmdir()

        # A real permission denial, asserted only where this process can
        # actually be denied -- running as root would make the mode a no-op and
        # the assertion a decoration.
        self.queue_path.write_text("", encoding="utf-8")
        self.queue_path.chmod(0o000)
        try:
            self.queue_path.read_text(encoding="utf-8")
        except PermissionError:
            self.assertIsNone(worker_failure_policy.dispatch_pool_usage(config, state))
            self.assertEqual(self._select(config, state), "Codex")
        finally:
            self.queue_path.chmod(0o600)

    def test_a_pool_without_a_quota_ceiling_is_still_bounded_by_its_slots(self) -> None:
        """An absent quota is not an absent pool.

        With no `max_concurrent` the effective limit is None, which used to be
        read as "unbounded" and returned True on the spot. The five processes
        behind the account do not disappear because nobody wrote a number: all
        five are spoken for here, and the two idle aliases still have nowhere
        to run.
        """
        self._queue([self._pending(f"evt-{index}") for index in range(self.SLOT_LIMIT)])
        config = self._config(max_concurrent=None)
        state = self._state()

        self.assertIsNone(
            worker_failure_policy.account_pool_effective_concurrency(config, state, "antigravity")
        )
        self.assertEqual(
            worker_failure_policy.account_pool_physical_capacity(config, "antigravity"),
            self.SLOT_LIMIT,
        )
        self.assertEqual(
            worker_failure_policy.dispatch_pool_usage(config, state).get("agy_main"),
            self.SLOT_LIMIT,
        )
        for alias in ("Antigravity", "Antigravity3"):
            with self.subTest(alias=alias):
                self.assertFalse(
                    worker_failure_policy.account_pool_has_free_dispatch_slot(
                        config, state, alias, worker_failure_policy.dispatch_pool_usage(config, state)
                    )
                )
        self.assertEqual(self._select(config, state), "Codex")

    def test_a_quota_ceiling_above_the_slot_count_does_not_create_slots(self) -> None:
        """Permission to run ten is not ten processes.

        Comparing usage against the quota alone would find five of ten used and
        call the account free, when the account has exactly five slots and every
        one of them is claimed. The lower of the two ceilings is the real one.
        """
        self._queue([self._pending(f"evt-{index}") for index in range(self.SLOT_LIMIT)])
        config = self._config(max_concurrent=10)
        state = self._state()

        self.assertEqual(
            worker_failure_policy.account_pool_effective_concurrency(config, state, "antigravity"),
            10,
        )
        self.assertEqual(
            worker_failure_policy.account_pool_physical_capacity(config, "antigravity"),
            self.SLOT_LIMIT,
        )
        # Each alias reports the shared five as if the five were its own, which
        # is why summing the per-agent capacities would answer fifteen.
        for alias in ("antigravity", "antigravity2", "antigravity3"):
            self.assertEqual(worker_failure_policy.agent_dispatch_capacity(config, alias), 5)

        self.assertEqual(self._select(config, state), "Codex")

    def test_room_under_both_ceilings_keeps_the_preference(self) -> None:
        """Partial capacity is capacity; the guard withholds only on saturation."""
        self._queue([self._pending(f"evt-{index}") for index in range(3)])
        config = self._config(max_concurrent=10)
        state = self._state()

        self.assertEqual(
            worker_failure_policy.dispatch_pool_usage(config, state).get("agy_main"), 3
        )
        self.assertTrue(
            worker_failure_policy.account_pool_has_free_dispatch_slot(
                config, state, "Antigravity", worker_failure_policy.dispatch_pool_usage(config, state)
            )
        )
        self.assertEqual(self._select(config, state), "Antigravity")

    def test_a_configured_ceiling_of_zero_is_a_ceiling(self) -> None:
        """The same rule as the runtime zero, stated in configuration.

        Taking the lower of two ceilings must not let a configured zero be
        rescued by a slot count of five.
        """
        config = self._config(max_concurrent=0)
        state = self._state()

        self.assertEqual(
            worker_failure_policy.account_pool_effective_concurrency(config, state, "antigravity"), 0
        )
        self.assertEqual(worker_failure_policy.dispatch_pool_usage(config, state), {})
        self.assertFalse(
            worker_failure_policy.account_pool_has_free_dispatch_slot(
                config, state, "Antigravity", {}
            )
        )
        self.assertEqual(self._select(config, state), "Codex")


def _git_run(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class QuotaSiblingFencingDirtyHandoffTests(unittest.TestCase):
    """End-to-end regression tests for sibling quota fencing and dirty worktree handoff recovery."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        _git_run(self.repo, "init", "--quiet")
        _git_run(self.repo, "config", "user.email", "test@pantheon.local")
        _git_run(self.repo, "config", "user.name", "Test Runner")
        (self.repo / "README.md").write_text("base repository content\n", encoding="utf-8")
        _git_run(self.repo, "add", "README.md")
        _git_run(self.repo, "commit", "--quiet", "-m", "initial base commit")
        _git_run(self.repo, "branch", "-M", "dev")

        self.remote = self.root / "origin.git"
        self.remote.mkdir(parents=True, exist_ok=True)
        _git_run(self.remote, "init", "--bare", "--quiet")
        _git_run(self.repo, "remote", "add", "origin", str(self.remote))
        _git_run(self.repo, "push", "--quiet", "-u", "origin", "dev")

        self.worktree = self.root / "worktrees" / "pantheon" / "task-sibling-001"
        self.worktree.parent.mkdir(parents=True, exist_ok=True)
        _git_run(self.repo, "worktree", "add", "-b", "task/TASK-SIBLING-001", str(self.worktree), "dev")
        _git_run(self.repo, "push", "--quiet", "-u", "origin", "task/TASK-SIBLING-001")
        self.head_sha = _git_run(self.worktree, "rev-parse", "HEAD")

        self.status_file = self.root / "ai-status.json"
        self.activity_log = self.root / "activity.jsonl"
        self.event_queue = self.root / "event_queue.jsonl"
        self.event_queue.write_text("", encoding="utf-8")

        self.status_data: dict[str, Any] = {
            "project": "pantheon",
            "agents": [
                {"name": "Antigravity", "status": "running"},
                {"name": "Antigravity2", "status": "running"},
                {"name": "Codex", "status": "idle"},
                {"name": "Codex2", "status": "idle"},
                {"name": "Claude", "status": "idle"},
            ],
            "tasks": [
                {
                    "id": "TASK-SIBLING-001",
                    "title": "Sibling Task",
                    "owner": "Antigravity2",
                    "reviewer": "Codex2",
                    "status": "todo",
                    "repository": "pantheon",
                },
                {
                    "id": "TASK-TRIGGER-001",
                    "title": "Triggering Task",
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "status": "todo",
                    "repository": "pantheon",
                },
                {
                    "id": "TASK-INDEPENDENT-001",
                    "title": "Independent Task",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "todo",
                    "repository": "pantheon",
                },
            ],
            "handoffs": [],
            "blockers": [],
        }
        self.status_file.write_text(json.dumps(self.status_data, indent=2), encoding="utf-8")
        (self.root / "approval_queue.json").write_text(json.dumps({"pending": [], "history": []}), encoding="utf-8")

        self.config: dict[str, Any] = {
            "paths": {
                "status_file": str(self.status_file),
                "state_file": str(self.root / "runtime-state.json"),
                "activity_log": str(self.activity_log),
                "event_queue": str(self.event_queue),
                "approval_queue": str(self.root / "approval_queue.json"),
                "approval_history": str(self.root / "approval_history.json"),
                "delivery_queue": str(self.root / "delivery_queue.jsonl"),
            },
            "schema": {"assignee_field": "owner"},
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": None,
                        "local_path": str(self.repo),
                        "default_branch": "dev",
                    }
                }
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "worker_worktrees": {"root": str(self.root / "worktrees")},
            "worker_retry": {
                "enabled": True,
                "max_attempts": 3,
                "transient_error_patterns": ["retryablequotaerror", "resource_exhausted"],
            },
            "worker_reassignment": {
                "enabled": True,
                "after_attempts": 1,
                "reassign_on_terminal_failure": True,
                "eligible_statuses": ["todo", "in_progress", "review"],
                "owner_fallbacks": {
                    "antigravity": ["Codex", "Claude"],
                    "antigravity2": ["Codex", "Claude"],
                    "Antigravity": ["Codex", "Claude"],
                    "Antigravity2": ["Codex", "Claude"],
                },
                "reviewer_fallbacks": {
                    "codex": ["Claude"],
                    "codex2": ["Claude"],
                    "Codex": ["Claude"],
                    "Codex2": ["Claude"],
                },
            },
            "provider_guardrails": {
                "pause_on_capacity_failure": True,
                "pause_on_auth_failure": True,
                "capacity_pause_seconds": 900,
                "quota_terminal_pause_seconds": 900,
            },
            "providers": {
                "antigravity": {"dispatch_group": "antigravity", "delivery_mode": "antigravity"},
                "antigravity2": {"dispatch_group": "antigravity", "delivery_mode": "antigravity"},
                "codex": {"dispatch_group": "codex", "delivery_mode": "codex"},
                "codex2": {"dispatch_group": "codex", "delivery_mode": "codex"},
                "claude": {"dispatch_group": "claude", "delivery_mode": "claude_cli"},
            },
            "agents": {
                "antigravity": {
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                },
                "antigravity2": {
                    "display_name": "Antigravity2",
                    "provider": "antigravity2",
                    "adapter": "antigravity",
                    "account_pool": "antigravity_main",
                },
                "codex": {
                    "display_name": "Codex",
                    "provider": "codex",
                    "adapter": "codex",
                    "account_pool": "codex_main",
                },
                "codex2": {
                    "display_name": "Codex2",
                    "provider": "codex2",
                    "adapter": "codex",
                    "account_pool": "codex_main",
                },
                "claude": {
                    "display_name": "Claude",
                    "provider": "claude",
                    "adapter": "claude_cli",
                    "account_pool": "claude_main",
                },
            },
            "account_pools": {
                "antigravity_main": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["antigravity", "antigravity2"],
                },
                "codex_main": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["codex", "codex2"],
                },
                "claude_main": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["claude"],
                },
            },
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _interrupted_merge_fixture(self):
        (self.worktree / "task.py").write_text("value = 1\n")
        _git_run(self.worktree, "add", "task.py")
        _git_run(self.worktree, "commit", "-m", "task progress")
        (self.repo / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "upstream.py")
        _git_run(self.repo, "commit", "-m", "upstream progress")
        _git_run(self.repo, "push", "origin", "dev")
        _git_run(self.worktree, "merge", "--no-commit", "dev")
        (self.worktree / "README.md").write_text("unfinished owner change\n")
        worker = {
            "run_id": "run-merge", "provider": "antigravity2", "agent_id": "antigravity2",
            "task_id": "TASK-SIBLING-001", "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001", "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch", "status": "running", "pid": 999999,
            "queue_event_id": "evt-merge",
        }
        state = {"workers": {"run-merge": worker}, "queue": {"events": {"evt-merge": {"status": "started"}}}}
        return worker, state

    def test_interrupted_merge_fence_preserves_and_allows_owner_continuation(self):
        worker, state = self._interrupted_merge_fixture()
        original_head = _git_run(self.worktree, "rev-parse", "HEAD")
        original_merge = _git_run(self.worktree, "rev-parse", "MERGE_HEAD")
        original_index = _git_run(self.worktree, "ls-files", "--stage")
        with (mock.patch.object(supervisor, "pid_is_alive", return_value=False),
              mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
              mock.patch("status_transition.sync_status_pipeline", return_value=True)):
            settled = worker_failure_policy._settle_fenced_sibling_worker(
                self.config, state, worker, "antigravity_main", "Individual quota reached")
        self.assertTrue(settled)
        self.assertEqual(worker["status"], "failed")
        self.assertIsNone(worker.get("pending_fence"))
        self.assertNotIn("reassigned_to", worker)
        self.assertEqual(_git_run(self.worktree, "rev-parse", "HEAD"), original_head)
        self.assertEqual(_git_run(self.worktree, "rev-parse", "MERGE_HEAD"), original_merge)
        self.assertEqual(_git_run(self.worktree, "ls-files", "--stage"), original_index)
        backup = next((self.root / ".orchestrator/worktree-dirt-backups").iterdir())
        self.assertEqual((backup / "git-state/MERGE_HEAD").read_text().strip(), original_merge)
        self.assertTrue((backup / "git-state/index").is_file())
        self.assertEqual((backup / "files/README.md").read_text(), "unfinished owner change\n")
        request = self._owner_request()
        ok, error = worker_workspace.prepare_worker_workspace(self.config, state, request, queue_event_id="evt-resume", target_agent="Antigravity2")
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")
        self.assertIn("INTERRUPTED MERGE RECOVERY", request.message)
        self.assertEqual(_git_run(self.worktree, "rev-parse", "MERGE_HEAD"), original_merge)

    def test_interrupted_merge_seal_rejects_changed_metadata_or_index(self):
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
        self.assertTrue(outcome)
        request = DeliveryRequest(agent_id="antigravity2", provider="antigravity2", delivery_mode="antigravity", message="resume",
                                  task_id="TASK-SIBLING-001", reason="owned_ready_dispatch")
        def allowed():
            return worker_workspace.sealed_owner_continuation_allowed(self.config, state, request, task,
                target_agent="Antigravity2", worktree_path=self.worktree, branch="task/TASK-SIBLING-001")
        self.assertTrue(allowed()[0])
        merge_msg = Path(_git_run(self.worktree, "rev-parse", "--git-path", "MERGE_MSG"))
        original = merge_msg.read_bytes()
        merge_msg.write_bytes(original + b"changed\n")
        self.assertEqual(allowed(), (False, "merge_state_changed"))
        merge_msg.write_bytes(original)
        self.assertTrue(allowed()[0])
        _git_run(self.worktree, "add", "README.md")
        self.assertEqual(allowed(), (False, "merge_state_changed"))

    def test_interrupted_merge_seal_rejects_reviewer_helper_and_foreign_owner(self):
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        for reason, target in [("review_ready_dispatch", "Antigravity2"), ("helper_claim_dispatch", "Antigravity2"), ("owned_ready_dispatch", "Claude")]:
            with self.subTest(reason=reason, target=target):
                request = DeliveryRequest(agent_id="antigravity2", provider="antigravity2", delivery_mode="antigravity", message="resume",
                                          task_id="TASK-SIBLING-001", reason=reason)
                allowed, _ = worker_workspace.sealed_owner_continuation_allowed(self.config, state, request, task,
                    target_agent=target, worktree_path=self.worktree, branch="task/TASK-SIBLING-001")
                self.assertFalse(allowed)

    def test_interrupted_merge_with_index_lock_remains_blocked(self):
        worker, state = self._interrupted_merge_fixture()
        lock = Path(_git_run(self.worktree, "rev-parse", "--git-path", "index.lock"))
        lock.write_text("writer still holds index")
        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=self.status_data["tasks"][0])
        self.assertFalse(outcome)
        self.assertEqual(outcome.reason, "git_operation_in_progress")
        self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))

    # --- ODP-ORCH-AUTONOMOUS-RECOVERY-001 review findings R1 / R2 ---------------

    def _sibling_worker_state(self) -> tuple[dict[str, Any], dict[str, Any]]:
        worker = {
            "run_id": "run-merge", "provider": "antigravity2", "agent_id": "antigravity2",
            "task_id": "TASK-SIBLING-001", "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001", "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch", "status": "running", "pid": 999999,
            "queue_event_id": "evt-merge",
        }
        state = {"workers": {"run-merge": worker}, "queue": {"events": {"evt-merge": {"status": "started"}}}}
        return worker, state

    def _git_path(self, marker: str) -> Path:
        raw = Path(_git_run(self.worktree, "rev-parse", "--git-path", marker))
        return raw if raw.is_absolute() else self.worktree / raw

    def _owner_request(self) -> DeliveryRequest:
        return DeliveryRequest(agent_id="antigravity2", provider="antigravity2", delivery_mode="antigravity",
                               message="resume", task_id="TASK-SIBLING-001", reason="owned_ready_dispatch")

    def _owner_seal_allowed(self, state, task) -> tuple[bool, str]:
        return worker_workspace.sealed_owner_continuation_allowed(
            self.config, state, self._owner_request(), task, target_agent="Antigravity2",
            worktree_path=self.worktree, branch="task/TASK-SIBLING-001")

    def _owner_lease(self, state) -> tuple[bool, str | None, DeliveryRequest]:
        request = self._owner_request()
        ok, error = worker_workspace.prepare_worker_workspace(
            self.config, state, request, queue_event_id="evt-resume", target_agent="Antigravity2")
        return ok, error, request

    def _worktree_identity(self) -> tuple[str, str, str, bytes]:
        return (
            _git_run(self.worktree, "rev-parse", "HEAD"),
            _git_run(self.worktree, "ls-files", "--stage"),
            _git_run(self.worktree, "status", "--porcelain=v1"),
            (self.worktree / "README.md").read_bytes(),
        )

    def test_owner_dirty_seal_keeps_git_operation_started_after_seal_blocked(self):
        """R1: a cherry-pick, revert or rebase that appears after an ordinary dirty seal can
        leave HEAD, the index and every dirty byte untouched; the lease must stay refused."""
        # The task branch already carries upstream.py; dev later gains an identical commit,
        # so cherry-picking it onto the task branch stops as a real empty cherry-pick.
        (self.worktree / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.worktree, "add", "upstream.py")
        _git_run(self.worktree, "commit", "-m", "task adds upstream")
        (self.repo / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "upstream.py")
        _git_run(self.repo, "commit", "-m", "dev adds upstream")
        _git_run(self.repo, "push", "origin", "dev")
        dev_commit = _git_run(self.repo, "rev-parse", "dev")
        (self.worktree / "README.md").write_text("unfinished owner change\n")
        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "owner_dirty")
        sealed_identity = self._worktree_identity()
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_dirt")

        def start_cherry_pick() -> None:
            proc = subprocess.run(["git", "cherry-pick", dev_commit], cwd=self.worktree,
                                  capture_output=True, text=True, check=False)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(self._git_path("CHERRY_PICK_HEAD").is_file())

        revert_head = self._git_path("REVERT_HEAD")
        rebase_dir = self._git_path("rebase-merge")
        operations = [
            ("empty cherry-pick", start_cherry_pick, lambda: _git_run(self.worktree, "cherry-pick", "--quit")),
            ("revert", lambda: revert_head.write_text(sealed_identity[0] + "\n"), revert_head.unlink),
            ("rebase", rebase_dir.mkdir, rebase_dir.rmdir),
        ]
        for name, start, stop in operations:
            with self.subTest(operation=name):
                start()
                self.assertEqual(self._worktree_identity(), sealed_identity,
                                 "the operation must be invisible to HEAD, index and dirty bytes for this case to bite")
                self.assertEqual(self._owner_seal_allowed(state, task), (False, "git_operation_in_progress"))
                ok, error, request = self._owner_lease(state)
                self.assertFalse(ok)
                self.assertIn("unresolved_git_operation", str(error))
                self.assertNotIn("worktree_continuation", request.metadata)
                self.assertEqual(self._worktree_identity(), sealed_identity)
                self.assertIs(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"], record)
                stop()
                ok, error, request = self._owner_lease(state)
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_dirt")

    def _interrupted_autostash_merge_fixture(self) -> tuple[dict[str, Any], dict[str, Any]]:
        (self.worktree / "task.py").write_text("value = 1\n")
        _git_run(self.worktree, "add", "task.py")
        _git_run(self.worktree, "commit", "-m", "task progress")
        (self.repo / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "upstream.py")
        _git_run(self.repo, "commit", "-m", "upstream progress")
        _git_run(self.repo, "push", "origin", "dev")
        (self.worktree / "README.md").write_text("parked pre-merge owner change\n")
        _git_run(self.worktree, "merge", "--no-commit", "--autostash", "dev")
        return self._sibling_worker_state()

    def test_interrupted_autostash_merge_backs_up_parked_work_and_seals_the_pointer(self):
        """R2: `git merge --autostash` parks the pre-merge dirty work in a commit that only
        MERGE_AUTOSTASH names; it is neither in the worktree nor in any patch, so the backup
        must carry it and the seal must notice the pointer changing, vanishing or dangling."""
        worker, state = self._interrupted_autostash_merge_fixture()
        task = self.status_data["tasks"][0]
        autostash_file = self._git_path("MERGE_AUTOSTASH")
        autostash_oid = autostash_file.read_text().strip()
        self.assertEqual(_git_run(self.worktree, "cat-file", "-t", autostash_oid), "commit")
        self.assertEqual((self.worktree / "README.md").read_text(), "base repository content\n")
        self.assertNotIn("README.md", _git_run(self.worktree, "status", "--porcelain=v1"))

        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]["reason"], "interrupted_merge")
        backup = next((self.root / ".orchestrator/worktree-dirt-backups").iterdir())
        self.assertEqual((backup / "git-state/MERGE_AUTOSTASH").read_bytes(), autostash_file.read_bytes())
        worktree_patch = backup / "git-state/MERGE_AUTOSTASH-worktree.patch"
        self.assertIn(b"parked pre-merge owner change", worktree_patch.read_bytes())
        self.assertTrue((backup / "git-state/MERGE_AUTOSTASH-index.patch").is_file())
        self.assertNotIn(b"parked pre-merge owner change", (backup / "unstaged.patch").read_bytes())
        self.assertNotIn(b"parked pre-merge owner change", (backup / "staged.patch").read_bytes())
        checksums = json.loads((backup / "backup_checksums.sha256").read_text(encoding="utf-8"))
        for name in ("git-state/MERGE_AUTOSTASH", "git-state/MERGE_AUTOSTASH-worktree.patch",
                     "git-state/MERGE_AUTOSTASH-index.patch"):
            self.assertIn(name, checksums)

        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")
        self.assertEqual(autostash_file.read_text().strip(), autostash_oid)

        original = autostash_file.read_bytes()
        head_sha = _git_run(self.worktree, "rev-parse", "HEAD")

        def as_symlink() -> None:
            autostash_file.unlink()
            autostash_file.symlink_to(self._git_path("MERGE_HEAD"))

        drifts = [
            ("pointer changed to another commit", lambda: autostash_file.write_text(head_sha + "\n")),
            ("pointer deleted", autostash_file.unlink),
            ("pointer dangling", lambda: autostash_file.write_text("0" * 40 + "\n")),
            ("pointer replaced by symlink", as_symlink),
        ]
        for name, drift in drifts:
            with self.subTest(drift=name):
                drift()
                self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
                ok, error, request = self._owner_lease(state)
                self.assertFalse(ok)
                self.assertNotIn("worktree_continuation", request.metadata)
                if autostash_file.is_symlink() or autostash_file.exists():
                    autostash_file.unlink()
                autostash_file.write_bytes(original)
                self.assertTrue(self._owner_seal_allowed(state, task)[0])

        # Once git prunes the parked commit the merge can no longer be resumed exactly:
        # the seal fails closed, and the backup still holds the parked content.
        _git_run(self.worktree, "gc", "--prune=now", "--quiet")
        pruned = subprocess.run(["git", "cat-file", "-e", autostash_oid], cwd=self.worktree,
                                capture_output=True, check=False)
        self.assertNotEqual(pruned.returncode, 0)
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        self.assertIn(b"parked pre-merge owner change", worktree_patch.read_bytes())

    def test_interrupted_merge_seal_rejects_autostash_added_after_seal(self):
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        autostash_file = self._git_path("MERGE_AUTOSTASH")
        self.assertFalse(autostash_file.exists())
        autostash_file.write_text(_git_run(self.worktree, "rev-parse", "HEAD") + "\n")
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)
        autostash_file.unlink()
        self.assertTrue(self._owner_seal_allowed(state, task)[0])

    def test_interrupted_merge_seal_rejects_symlink_target_drift(self):
        """R3: dirty symlink target drift after seal must be detected and rejected."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        link_path = self.worktree / "symlink.txt"
        link_path.symlink_to("task.py")
        _git_run(self.worktree, "add", "symlink.txt")
        # Ensure porcelain code is AM before seal (staged as task.py, worktree points to README.md)
        link_path.unlink()
        link_path.symlink_to("README.md")
        self.assertIn("AM symlink.txt", _git_run(self.worktree, "status", "--porcelain=v1"))

        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]["reason"], "interrupted_merge")

        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        # Mutate symlink target after seal (still AM in porcelain status!)
        link_path.unlink()
        link_path.symlink_to("upstream.py")
        self.assertIn("AM symlink.txt", _git_run(self.worktree, "status", "--porcelain=v1"))

        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

        # Restore original symlink target
        link_path.unlink()
        link_path.symlink_to("README.md")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

    def test_interrupted_merge_seal_rejects_hardlink_byte_drift(self):
        """R3: dirty file content drift via hardlink or edit after seal must be detected and rejected."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        hardlink_path = self.worktree / "hardlink_readme.md"
        os.link(self.worktree / "README.md", hardlink_path)
        self.assertGreater(os.stat(self.worktree / "README.md").st_nlink, 1)

        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]["reason"], "interrupted_merge")

        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        # Mutate content of hardlinked README.md after seal
        (self.worktree / "README.md").write_text("drifted hardlink content after seal\n")

        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

        # Restore original content
        (self.worktree / "README.md").write_text("unfinished owner change\n")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

    def test_interrupted_merge_seal_rejects_empty_porcelain_merge_status_failure_and_dirty_drift(self):
        """R4: An interrupted merge with empty porcelain status must fail closed on git status failure and dirty drift."""
        # Create divergent allow-empty commits so git merge creates MERGE_HEAD with clean porcelain
        _git_run(self.repo, "commit", "--allow-empty", "-m", "upstream empty progress")
        _git_run(self.repo, "push", "origin", "dev")
        _git_run(self.worktree, "commit", "--allow-empty", "-m", "task empty progress")
        _git_run(self.worktree, "merge", "--no-commit", "dev")

        # Confirm MERGE_HEAD exists and porcelain status is clean
        self.assertTrue(bool(_git_run(self.worktree, "rev-parse", "MERGE_HEAD")))
        self.assertEqual(_git_run(self.worktree, "status", "--porcelain=v1"), "")

        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]

        # 1. Normal seal of clean porcelain merge succeeds and allows continuation
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]["reason"], "interrupted_merge")

        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        # 2. Status failure + dirty drift after seal: fail closed
        _git_run(self.worktree, "config", "status.showUntrackedFiles", "invalid")
        (self.worktree / "README.md").write_text("dirty bytes after seal\n")
        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=self.worktree,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(worktree_cleanliness.inspect_worktree(self.worktree).kind, "status_failed")

        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

        # 3. Status succeeds, but sees dirty file added after seal -> rejects drift
        _git_run(self.worktree, "config", "--unset", "status.showUntrackedFiles")
        self.assertEqual(worktree_cleanliness.inspect_worktree(self.worktree).kind, "owner_dirty")
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

        # 4. Restore dirty file to exact sealed clean state -> allows continuation again
        (self.worktree / "README.md").write_text("base repository content\n", encoding="utf-8")
        self.assertEqual(worktree_cleanliness.inspect_worktree(self.worktree).kind, "clean")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

    def test_interrupted_merge_seal_refuses_when_status_fails_at_seal_time(self):
        """R4: If git status cannot be read at preservation time, an interrupted_merge continuation seal is not created."""
        _git_run(self.repo, "commit", "--allow-empty", "-m", "upstream empty progress 2")
        _git_run(self.repo, "push", "origin", "dev")
        _git_run(self.worktree, "commit", "--allow-empty", "-m", "task empty progress 2")
        _git_run(self.worktree, "merge", "--no-commit", "dev")

        _git_run(self.worktree, "config", "status.showUntrackedFiles", "invalid")
        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]

        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
        self.assertFalse(outcome)
        self.assertEqual(outcome.reason, "status_unreadable")
        self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))
        _git_run(self.worktree, "config", "--unset", "status.showUntrackedFiles")

    def _merge_snapshot_without_raw_index(self) -> dict[str, bytes]:
        snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
        self.assertIsNotNone(snapshot)
        return {name: data for name, data in snapshot.items() if name != "index"}

    def test_interrupted_merge_seal_rejects_executable_mode_drift(self):
        """R5: chmod +x on an already-dirty file leaves porcelain, HEAD, logical index, merge
        metadata and bytes untouched; Git still records the mode change, so the seal must reject it."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        readme = self.worktree / "README.md"
        hardlink = self.worktree / "hardlink_readme.md"
        os.link(readme, hardlink)
        mode_before = stat.S_IMODE(readme.lstat().st_mode)
        self.assertFalse(mode_before & stat.S_IXUSR)

        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        sealed_record = dict(record)
        sealed_identity = self._worktree_identity()
        sealed_snapshot = self._merge_snapshot_without_raw_index()
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        for label, chmod_path in (("direct", readme), ("hardlink", hardlink)):
            with self.subTest(drift=label):
                os.chmod(chmod_path, mode_before | stat.S_IXUSR)
                # Only the mode moved: same porcelain code, HEAD, logical index, bytes and merge metadata.
                self.assertEqual(self._worktree_identity(), sealed_identity)
                self.assertEqual(self._merge_snapshot_without_raw_index(), sealed_snapshot)
                self.assertIn("mode change 100644 => 100755 README.md", _git_run(self.worktree, "diff", "--summary"))

                self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
                ok, error, request = self._owner_lease(state)
                self.assertFalse(ok)
                self.assertNotIn("worktree_continuation", request.metadata)
                self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"], sealed_record)
                self.assertEqual(self._worktree_identity(), sealed_identity)

                os.chmod(chmod_path, mode_before)
                self.assertEqual(_git_run(self.worktree, "diff", "--summary"), "")
                self.assertTrue(self._owner_seal_allowed(state, task)[0])
                ok, error, request = self._owner_lease(state)
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        # A stat-cache refresh with neither content nor mode change must keep the seal:
        # mtime, ctime and the raw index are intentionally not part of the binding.
        os.utime(readme, None)
        _git_run(self.worktree, "status", "--porcelain=v1")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

    def test_interrupted_merge_refuses_seal_and_quarantine_for_submodule(self):
        """A tracked submodule in dirty entries cannot be completely sealed or backed up across repositories;
        preserve_dead_worker_worktree refuses quarantine, no interrupted_merge seal is recorded, and
        both seal creation and continuation fail closed."""
        subrepo = self.root / "subrepo"
        subrepo.mkdir()
        _git_run(subrepo, "init", "--quiet")
        _git_run(subrepo, "config", "user.email", "test@pantheon.local")
        _git_run(subrepo, "config", "user.name", "Test Runner")
        commits = []
        for revision in range(3):
            (subrepo / "lib.py").write_text(f"lib = {revision}\n")
            _git_run(subrepo, "add", "lib.py")
            _git_run(subrepo, "commit", "--quiet", "-m", f"lib {revision}")
            commits.append(_git_run(subrepo, "rev-parse", "HEAD"))
        _git_run(self.worktree, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(subrepo), "sub")
        _git_run(self.worktree, "commit", "--quiet", "-m", "add submodule")
        sub = self.worktree / "sub"
        self.assertEqual(_git_run(sub, "rev-parse", "HEAD"), commits[2])

        (self.repo / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "upstream.py")
        _git_run(self.repo, "commit", "-m", "upstream progress")
        _git_run(self.repo, "push", "origin", "dev")
        _git_run(self.worktree, "merge", "--no-commit", "dev")
        _git_run(sub, "checkout", "--quiet", commits[1])
        porcelain = subprocess.run(
            ["git", "status", "--porcelain=v1"], cwd=self.worktree, capture_output=True, text=True, check=True
        ).stdout
        self.assertEqual(porcelain, " M sub\nA  upstream.py\n")

        # Direct fingerprint check must fail closed (return None)
        inspection = inspect_worktree(self.worktree)
        self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(self.worktree, inspection))

        snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
        self.assertIsNotNone(snapshot)
        self.assertIsNone(worker_workspace._interrupted_merge_fingerprint(snapshot, self.worktree, inspection))

        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]

        # Quarantine must be refused and no handoff block written
        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
        self.assertFalse(outcome)
        self.assertEqual(getattr(outcome, "reason", ""), "nested_repository_not_supported")
        self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "no_handoff_block"))

        # No backup directory should have been created with incomplete contents
        backup_parent = self.root / ".orchestrator" / "worktree-dirt-backups"
        if backup_parent.exists():
            self.assertEqual(list(backup_parent.iterdir()), [])

    def test_interrupted_merge_refuses_seal_and_quarantine_for_untracked_nested_repo(self):
        """An untracked nested git checkout in dirty entries cannot be completely sealed or backed up;
        quarantine is refused, no continuation seal is recorded, and the fingerprint is None."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        nested = self.worktree / "nested"
        nested.mkdir()
        _git_run(nested, "init", "--quiet")
        _git_run(nested, "config", "user.email", "test@pantheon.local")
        _git_run(nested, "config", "user.name", "Test Runner")
        (nested / "lib.py").write_text("lib = 0\n")
        _git_run(nested, "add", "lib.py")
        _git_run(nested, "commit", "--quiet", "-m", "nested commit")
        self.assertIn("?? nested/", _git_run(self.worktree, "status", "--porcelain=v1"))

        # Direct fingerprint check must return None
        inspection = inspect_worktree(self.worktree)
        self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(self.worktree, inspection))
        snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
        self.assertIsNone(worker_workspace._interrupted_merge_fingerprint(snapshot, self.worktree, inspection))

        # Quarantine must be refused
        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
        self.assertFalse(outcome)
        self.assertEqual(getattr(outcome, "reason", ""), "nested_repository_not_supported")
        self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "no_handoff_block"))

    def test_interrupted_merge_continuation_refuses_when_nested_repo_introduced_post_seal(self):
        """If an untracked nested repository or submodule is introduced into a worktree after an
        interrupted merge was sealed, continuation must fail closed with merge_state_changed."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        # Clean interrupted merge seals successfully initially
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        sealed_record = dict(record)
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

        # Now introduce an untracked nested checkout
        nested = self.worktree / "nested"
        nested.mkdir()
        _git_run(nested, "init", "--quiet")
        _git_run(nested, "config", "user.email", "test@pantheon.local")
        _git_run(nested, "config", "user.name", "Test Runner")
        (nested / "lib.py").write_text("lib = 0\n")
        _git_run(nested, "add", "lib.py")
        _git_run(nested, "commit", "--quiet", "-m", "nested commit")

        # Continuation must now be rejected
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"], sealed_record)

        # Removing the nested checkout restores continuation
        shutil.rmtree(nested)
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["worktree_continuation"], "sealed_owner_merge")

    def test_interrupted_merge_continuation_refuses_when_submodule_introduced_or_drifted_post_seal(self):
        """If a submodule is added or has staged/unstaged changes (including MM->MM index changes)
        after a clean interrupted merge was sealed, continuation must fail closed."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        # Clean interrupted merge seals successfully initially
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        sealed_record = dict(record)
        self.assertTrue(self._owner_seal_allowed(state, task)[0])

        # Add submodule after seal
        subrepo = self.root / "subrepo2"
        subrepo.mkdir()
        _git_run(subrepo, "init", "--quiet")
        _git_run(subrepo, "config", "user.email", "test@pantheon.local")
        _git_run(subrepo, "config", "user.name", "Test Runner")
        (subrepo / "lib.py").write_text("lib = 1\n")
        _git_run(subrepo, "add", "lib.py")
        _git_run(subrepo, "commit", "--quiet", "-m", "init sub")
        _git_run(self.worktree, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(subrepo), "sub2")

        # Continuation must fail closed
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"], sealed_record)

    def test_interrupted_merge_backup_checksums_directory_symlink_by_target(self):
        """Every preserved symlink is checksummed by target, including one that resolves to a
        directory inside the backup, which os.walk lists under directory names and never descends."""
        (self.worktree / "docs").mkdir()
        (self.worktree / "docs" / "notes.md").write_text("tracked note\n")
        _git_run(self.worktree, "add", "docs/notes.md")
        _git_run(self.worktree, "commit", "--quiet", "-m", "add docs")
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]
        (self.worktree / "docs" / "notes.md").write_text("edited note\n")
        (self.worktree / "docs_link").symlink_to("docs")
        porcelain = _git_run(self.worktree, "status", "--porcelain=v1")
        self.assertIn("M docs/notes.md", porcelain)
        self.assertIn("?? docs_link", porcelain)

        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        backup = next((self.root / ".orchestrator/worktree-dirt-backups").iterdir())
        link_copy = backup / "files" / "docs_link"
        self.assertTrue(os.path.islink(link_copy))
        self.assertEqual(os.readlink(link_copy), "docs")
        self.assertTrue((backup / "files" / "docs" / "notes.md").is_file())
        self.assertTrue(link_copy.is_dir(), "the preserved link resolves to a directory inside the backup")
        checksums = json.loads((backup / "backup_checksums.sha256").read_text(encoding="utf-8"))
        self.assertEqual(checksums["files/docs_link"], "symlink:" + hashlib.sha256(b"docs").hexdigest())
        self.assertEqual(checksums["files/docs/notes.md"], hashlib.sha256(b"edited note\n").hexdigest())
        for rel_path, digest_value in checksums.items():
            candidate = backup / rel_path
            if digest_value.startswith("symlink:"):
                self.assertTrue(os.path.islink(candidate), rel_path)
            else:
                self.assertTrue(candidate.is_file(), rel_path)

    def test_interrupted_merge_submodule_ignore_dirty_and_all_refuses_preservation_and_continuation(self):
        """R8 regression: submodule.sub.ignore=dirty and ignore=all must be overridden with
        --ignore-submodules=none in inspection and quarantine, refusing interrupted-merge seal and
        continuation for submodules with dirty/staged changes."""
        subrepo = self.root / "subrepo_ignore"
        subrepo.mkdir()
        _git_run(subrepo, "init", "--quiet")
        _git_run(subrepo, "config", "user.email", "test@pantheon.local")
        _git_run(subrepo, "config", "user.name", "Test Runner")
        (subrepo / "lib.py").write_text("lib = 0\n")
        _git_run(subrepo, "add", "lib.py")
        _git_run(subrepo, "commit", "--quiet", "-m", "lib 0")

        _git_run(self.worktree, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(subrepo), "sub_ignored")
        _git_run(self.worktree, "config", "submodule.sub_ignored.ignore", "dirty")
        _git_run(self.worktree, "commit", "--quiet", "-m", "add sub_ignored")

        (self.repo / "upstream_r8.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "upstream_r8.py")
        _git_run(self.repo, "commit", "-m", "upstream progress")
        _git_run(self.repo, "push", "origin", "dev")
        _git_run(self.worktree, "merge", "--no-commit", "dev")

        # Dirty modification inside submodule (MM state in submodule)
        (self.worktree / "sub_ignored" / "lib.py").write_text("lib = modified\n")

        # inspect_worktree must detect dirty submodule despite ignore=dirty
        inspection = inspect_worktree(self.worktree)
        self.assertTrue(any(path == "sub_ignored" for _, path in inspection.entries))
        self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(self.worktree, inspection))

        snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
        self.assertIsNone(worker_workspace._interrupted_merge_fingerprint(snapshot, self.worktree, inspection))

        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]

        outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
        self.assertFalse(outcome)
        self.assertEqual(getattr(outcome, "reason", ""), "nested_repository_not_supported")
        self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))

        # Test with ignore=all as well
        _git_run(self.worktree, "config", "submodule.sub_ignored.ignore", "all")
        inspection_all = inspect_worktree(self.worktree)
        self.assertTrue(any(path == "sub_ignored" for _, path in inspection_all.entries))
        self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(self.worktree, inspection_all))

    def test_interrupted_merge_whitespace_filename_exact_fingerprint_and_drift_detection(self):
        """R9 regression: filenames with leading or trailing whitespace are parsed without trimming
        and their exact bytes bound into the interrupted-merge fingerprint."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        # Create an untracked file with trailing whitespace in its name
        ws_file = self.worktree / "draft note "
        ws_file.write_text("original note content\n")

        inspection = inspect_worktree(self.worktree)
        ws_entry = [path for _, path in inspection.entries if "draft note" in path]
        self.assertEqual(ws_entry, ["draft note "])

        # Seal and preservation should capture the exact filename and content
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])

        # Modify the content of the trailing-whitespace file
        ws_file.write_text("modified note content\n")

        # Continuation must fail closed due to byte drift
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

    def test_interrupted_merge_unreadable_file_fails_closed_without_corrupted_seal(self):
        """R10 regression: unreadable files (e.g. PermissionError) fail closed during interrupted
        merge preservation, seal calculation, and continuation check."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        unreadable = self.worktree / "private-note.txt"
        unreadable.write_text("secret\n")
        unreadable.chmod(000)
        try:
            inspection = inspect_worktree(self.worktree)
            # Direct fingerprint must return None (fail closed) instead of fixed read-failed hash
            self.assertIsNone(worker_workspace._interrupted_merge_worktree_fingerprint(self.worktree, inspection))
            snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
            self.assertIsNone(worker_workspace._interrupted_merge_fingerprint(snapshot, self.worktree, inspection))

            # Quarantine must refuse preservation
            outcome = worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task)
            self.assertFalse(outcome)
            self.assertEqual(getattr(outcome, "reason", ""), "unreadable_file")
            self.assertFalse(state.get("worker_worktrees", {}).get("handoff_blocks"))
        finally:
            unreadable.chmod(0o644)

    def test_interrupted_merge_framing_ambiguity_drift_and_stat_cache_refresh(self):
        """R11 regression: cross-entry binary serialization ambiguity is eliminated by hashing
        each file independently and using structured framing; drift across entries is detected
        and rejected while stat-cache refresh on unchanged files preserves continuation."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        first = self.worktree / "a"
        second = self.worktree / "b"
        first.write_bytes(b"x")
        second.write_bytes(b"y")
        first.chmod(0o644)
        second.chmod(0o644)

        # Seal and preservation should capture the two untracked files
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])

        # Stat-cache refresh (mtime touch without content changes) must keep continuation valid
        first.touch()
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata.get("worktree_continuation"), "sealed_owner_merge")

        # Framing drift attack: file b deleted, file a content forged to absorb old entry encoding
        first.write_bytes(b"x??\0b\0regular:100644\0y")
        second.unlink()

        after_inspection = inspect_worktree(self.worktree)
        after_snapshot = worker_workspace._interrupted_merge_snapshot(self.worktree)
        after_fingerprint = worker_workspace._interrupted_merge_fingerprint(after_snapshot, self.worktree, after_inspection)
        self.assertNotEqual(after_fingerprint, record["dirt_fingerprint"])

        # Direct seal check must refuse continuation due to state drift
        self.assertEqual(self._owner_seal_allowed(state, task), (False, "merge_state_changed"))

        # Full prepare_worker_workspace lease must fail closed without continuation metadata
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

    def test_interrupted_merge_seal_rejects_renamed_branch_and_resumes_after_restore(self):
        """R12 regression: symbolic HEAD branch is bound to interrupted-merge snapshot and seal,
        and verified during continuation; renaming the worktree branch rejects direct seal and full
        prepare_worker_workspace without continuation metadata, while restoring the branch resumes."""
        worker, state = self._interrupted_merge_fixture()
        task = self.status_data["tasks"][0]

        # Seal and preservation should capture the interrupted merge
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata.get("worktree_continuation"), "sealed_owner_merge")

        # Rename the branch in the worktree
        _git_run(self.worktree, "branch", "-m", "task/RENAMED-OTHER-TASK")

        # Direct seal check must refuse continuation
        allowed, reason = self._owner_seal_allowed(state, task)
        self.assertFalse(allowed)
        self.assertIn(reason, ("workspace_changed", "merge_state_changed"))

        # Full prepare_worker_workspace must fail closed with no continuation metadata
        ok, error, request = self._owner_lease(state)
        self.assertFalse(ok)
        self.assertNotIn("worktree_continuation", request.metadata)

        # Restore original branch name
        _git_run(self.worktree, "branch", "-m", "task/TASK-SIBLING-001")

        # Direct seal check and full prepare must succeed again
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata.get("worktree_continuation"), "sealed_owner_merge")

    def test_interrupted_autostash_merge_preserves_and_replays_with_configured_textconv(self):
        """R13 regression: autostash diff capture explicitly passes --no-textconv --no-ext-diff,
        ensuring configured textconv filters do not suppress or distort raw parked bytes and
        allowing exact backup patch replay."""
        (self.worktree / "README.md").write_text("alpha\nbeta\n", encoding="utf-8")
        (self.worktree / "task.py").write_text("value = 1\n")
        _git_run(self.worktree, "add", "README.md", "task.py")
        _git_run(self.worktree, "commit", "-m", "task progress")

        (self.repo / "README.md").write_text("alpha\nbeta\n", encoding="utf-8")
        (self.repo / "upstream.py").write_text("upstream = 1\n")
        _git_run(self.repo, "add", "README.md", "upstream.py")
        _git_run(self.repo, "commit", "-m", "upstream progress")
        _git_run(self.repo, "push", "origin", "dev")

        # Configure textconv for README.md that sorts lines
        info_attr = self._git_path("info/attributes")
        info_attr.parent.mkdir(parents=True, exist_ok=True)
        info_attr.write_text("README.md diff=records\n", encoding="utf-8")
        _git_run(self.worktree, "config", "diff.records.textconv", "sort")

        # dev base has "alpha\nbeta\n"; worktree modifies to "beta\nalpha\n"
        # Under `sort` textconv, both would sort to "alpha\nbeta\n" (0 diff lines)
        (self.worktree / "README.md").write_text("beta\nalpha\n", encoding="utf-8")
        _git_run(self.worktree, "merge", "--no-commit", "--autostash", "dev")

        worker, state = self._sibling_worker_state()
        task = self.status_data["tasks"][0]

        # Preserve dead worker worktree
        self.assertTrue(worker_workspace.preserve_dead_worker_worktree(self.config, state, worker, task=task))
        record = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        self.assertEqual(record["reason"], "interrupted_merge")

        backup = next((self.root / ".orchestrator/worktree-dirt-backups").iterdir())
        worktree_patch = backup / "git-state" / "MERGE_AUTOSTASH-worktree.patch"
        self.assertTrue(worktree_patch.is_file())
        patch_bytes = worktree_patch.read_bytes()
        self.assertGreater(len(patch_bytes), 0)
        self.assertIn(b"beta", patch_bytes)
        self.assertIn(b"alpha", patch_bytes)

        # Verify patch replay against base restores exact parked bytes
        apply_proc = subprocess.run(
            ["git", "apply", "--check", str(worktree_patch)],
            cwd=self.worktree,
            capture_output=True,
            check=False,
        )
        self.assertEqual(apply_proc.returncode, 0, apply_proc.stderr.decode("utf-8", errors="replace"))

        # Seal and lease continuation must succeed
        self.assertTrue(self._owner_seal_allowed(state, task)[0])
        ok, error, request = self._owner_lease(state)
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata.get("worktree_continuation"), "sealed_owner_merge")

    def test_sibling_quota_fence_preserves_dirty_worktree_and_allows_owner_continuation(self) -> None:
        """E2E: Sibling worker dirty changes (staged, unstaged, untracked) are backed up, sealed, and resumed by the same owner via prepare_worker_workspace."""
        # Create uncommitted staged, unstaged, and untracked work in the sibling's isolated worktree
        staged_file = self.worktree / "staged_impl.py"
        staged_file.write_text("print('staged work')\n", encoding="utf-8")
        _git_run(self.worktree, "add", "staged_impl.py")

        unstaged_file = self.worktree / "README.md"
        unstaged_file.write_text("modified readme unstaged work\n", encoding="utf-8")

        untracked_file = self.worktree / "untracked_impl.py"
        untracked_file.write_text("print('untracked work')\n", encoding="utf-8")

        inspection = inspect_worktree(self.worktree)
        self.assertEqual(inspection.kind, "owner_dirty")

        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
                "run-independent": {
                    "run_id": "run-independent",
                    "provider": "claude",
                    "agent_id": "claude",
                    "task_id": "TASK-INDEPENDENT-001",
                    "status": "running",
                    "pid": 999997,
                    "queue_event_id": "evt-indep-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                    "evt-indep-1": {"status": "started", "task_id": "TASK-INDEPENDENT-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        triggering_worker = state["workers"]["run-trigger"]
        quota_reason = "ERROR: You've hit your usage limit. Visit https://antigravity.google.com to upgrade or try again at 7:00 PM."

        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True), \
             mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, triggering_worker, quota_reason
            )

        self.assertEqual(fenced, 1)

        # Verify physical backup manifest, patches, and untracked files
        backup_root = self.root / ".orchestrator" / "worktree-dirt-backups"
        self.assertTrue(backup_root.exists(), "Backup directory must exist")
        backup_dirs = list(backup_root.glob("task-sibling-001-*"))
        self.assertEqual(len(backup_dirs), 1, "Exactly one backup dir created for sibling task")
        task_backup_dir = backup_dirs[0]

        manifest_data = json.loads((task_backup_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest_data.get("task_id"), "TASK-SIBLING-001")
        self.assertEqual(manifest_data.get("branch"), "task/TASK-SIBLING-001")
        self.assertEqual(manifest_data.get("head_sha"), self.head_sha)
        self.assertEqual(manifest_data.get("trigger"), "sibling_fenced")

        staged_patch = (task_backup_dir / "staged.patch").read_bytes()
        self.assertIn(b"staged_impl.py", staged_patch)
        self.assertIn(b"staged work", staged_patch)

        unstaged_patch = (task_backup_dir / "unstaged.patch").read_bytes()
        self.assertIn(b"modified readme unstaged work", unstaged_patch)

        untracked_backup = task_backup_dir / "untracked" / "untracked_impl.py"
        self.assertTrue(untracked_backup.exists())
        self.assertEqual(untracked_backup.read_text(encoding="utf-8"), "print('untracked work')\n")

        checksums_file = task_backup_dir / "backup_checksums.sha256"
        self.assertTrue(checksums_file.exists())

        sibling = state["workers"]["run-sibling"]
        self.assertEqual(sibling["status"], "failed")
        self.assertNotIn("reassigned_to", sibling)

        # Independent worker in claude_main pool was NOT touched
        independent = state["workers"]["run-independent"]
        self.assertEqual(independent["status"], "running")

        updated_task = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertIsNotNone(updated_task)
        self.assertEqual(updated_task.get("owner"), "Antigravity2")

        handoff_block = state["worker_worktrees"]["handoff_blocks"].get("TASK-SIBLING-001")
        self.assertIsNotNone(handoff_block)
        self.assertEqual(handoff_block.get("owner"), "Antigravity2")
        self.assertFalse(handoff_block.get("authorized_successor"))
        self.assertFalse(handoff_block.get("original_owner"))
        self.assertFalse(handoff_block.get("transferred_from"))
        self.assertFalse(handoff_block.get("transferred_to"))
        self.assertEqual(handoff_block.get("dirt_fingerprint"), inspection.fingerprint)
        self.assertEqual(handoff_block.get("head_sha"), self.head_sha)
        self.assertEqual(handoff_block.get("workspace_branch"), "task/TASK-SIBLING-001")
        self.assertEqual(handoff_block.get("workspace_path"), str(self.worktree.resolve()))

        owner_request = self._owner_request()
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            owner_request,
            queue_event_id="evt-sibling-1",
            target_agent="Antigravity2",
        )
        self.assertTrue(lease_ok, f"prepare_worker_workspace must succeed: {lease_err}")
        self.assertEqual(owner_request.metadata.get("worktree_continuation"), "sealed_owner_dirt")
        self.assertEqual(owner_request.metadata.get("workspace_mode"), "isolated_worktree")
        self.assertEqual(owner_request.metadata.get("workspace_path"), str(self.worktree.resolve()))

        _git_run(self.worktree, "add", "-A")
        _git_run(self.worktree, "commit", "--quiet", "-m", "TASK-SIBLING-001: complete task implementation")
        clean_inspection = inspect_worktree(self.worktree)
        self.assertEqual(clean_inspection.kind, "clean")

    def test_sibling_quota_fence_alive_terminating_dead_ordering(self) -> None:
        """Ordering: Alive -> terminating (pending fence) -> dead ordering verifies deferred settlement."""
        dirty_file = self.worktree / "in_progress.py"
        dirty_file.write_text("print('pending dirty')\n", encoding="utf-8")

        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        quota_reason = "ERROR: Free daily quota has been reached."

        # Step 1: fence_account_pool_workers runs while sibling process is still alive (shutdown in progress)
        with mock.patch.object(supervisor, "pid_is_alive", return_value=True), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as mock_term:
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, state["workers"]["run-trigger"], quota_reason
            )

        self.assertEqual(fenced, 1)
        mock_term.assert_called_once_with(999998)

        sibling = state["workers"]["run-sibling"]
        # Process is alive: pending fence recorded, but status remains running (active)
        self.assertIsNotNone(sibling.get("pending_fence"))
        self.assertEqual(sibling["pending_fence"]["pool_id"], "antigravity_main")
        self.assertEqual(sibling["status"], "running")
        self.assertIsNone(sibling.get("reassigned_to"))

        # Task owner in canonical status is UNCHANGED (Antigravity2)
        task_initial = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task_initial.get("owner"), "Antigravity2")

        # Queue event remains started (unfinalized)
        self.assertEqual(state["queue"]["events"]["evt-sibling-1"]["status"], "started")
        # No handoff block created yet
        self.assertNotIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

        # Step 2: poll_workers runs while process is STILL alive
        with mock.patch.object(supervisor, "pid_is_alive", return_value=True), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True) as mock_term2:
            supervisor.poll_workers(self.config, state)

        mock_term2.assert_called_once_with(999998)
        self.assertEqual(sibling["status"], "running")
        self.assertIsNotNone(sibling.get("pending_fence"))
        task_still_same = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task_still_same.get("owner"), "Antigravity2")

        # Step 3: poll_workers runs after process is confirmed dead
        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            changed = supervisor.poll_workers(self.config, state)

        self.assertTrue(changed)
        self.assertEqual(sibling["status"], "failed")
        self.assertNotIn("reassigned_to", sibling)
        self.assertIsNone(sibling.get("pending_fence"))

        task_after_death = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task_after_death.get("owner"), "Antigravity2")

        handoff_block = state["worker_worktrees"]["handoff_blocks"].get("TASK-SIBLING-001")
        self.assertIsNotNone(handoff_block)
        self.assertEqual(handoff_block.get("owner"), "Antigravity2")
        self.assertFalse(handoff_block.get("authorized_successor"))

        # Queue event finalized
        self.assertEqual(state["queue"]["events"]["evt-sibling-1"]["status"], "failed")

        owner_request = self._owner_request()
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            owner_request,
            queue_event_id="evt-sibling-1",
            target_agent="Antigravity2",
        )
        self.assertTrue(lease_ok, f"prepare_worker_workspace must succeed: {lease_err}")

    def test_sibling_quota_fence_failed_termination_preserves_active_state_without_reassign(self) -> None:
        """Failed termination: If SIGTERM fails to stop the worker process, status and ownership remain untouched."""
        (self.worktree / "uncommitted.py").write_text("print('writer active')\n", encoding="utf-8")
        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        quota_reason = "ERROR: Free daily quota has been reached."

        # Process is alive and cannot be terminated
        with mock.patch.object(supervisor, "pid_is_alive", return_value=True), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=False):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, state["workers"]["run-trigger"], quota_reason
            )

        self.assertEqual(fenced, 1)

        sibling = state["workers"]["run-sibling"]
        # Pending fence recorded, status remains running (active)
        self.assertEqual(sibling["status"], "running")
        self.assertIsNotNone(sibling.get("pending_fence"))

        # Canonical task owner is UNCHANGED (Antigravity2)
        task = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task.get("owner"), "Antigravity2")

        # Queue event remains started (active)
        self.assertEqual(state["queue"]["events"]["evt-sibling-1"]["status"], "started")

        # No handoff block created because active writer was present
        self.assertNotIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

    def test_sibling_quota_fence_backup_failure_refuses_reassignment_and_leaves_owner_unchanged(self) -> None:
        """Backup failure guard: If worktree preservation fails on dirty work, pending_fence remains retryable without dropping state, and recovers upon repair."""
        (self.worktree / "dirty.py").write_text("print('valuable dirty content')\n", encoding="utf-8")

        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        quota_reason = "ERROR: Free daily quota has been reached."

        # Simulate backup write failure on dead worker
        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True), \
             mock.patch.object(
                 supervisor,
                 "preserve_dead_worker_worktree",
                 return_value=worker_workspace.QuarantineOutcome(False, "backup_write_failed", "disk full during copy"),
             ), \
             mock.patch.object(
                 worker_workspace,
                 "preserve_dead_worker_worktree",
                 return_value=worker_workspace.QuarantineOutcome(False, "backup_write_failed", "disk full during copy"),
             ):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, state["workers"]["run-trigger"], quota_reason
            )

        self.assertEqual(fenced, 1)

        sibling = state["workers"]["run-sibling"]
        # Pending fence preserved for retry (NOT dropped as terminal failure)
        self.assertIsNotNone(sibling.get("pending_fence"))
        self.assertTrue(sibling.get("pending_fence", {}).get("preservation_failed"))
        self.assertIsNone(sibling.get("reassigned_to"))
        self.assertIn("backup_write_failed", str(sibling.get("last_error") or ""))

        # Canonical task owner is UNCHANGED (Antigravity2)
        task = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task.get("owner"), "Antigravity2")

        # Queue event remains started (pending settlement)
        self.assertEqual(state["queue"]["events"]["evt-sibling-1"]["status"], "started")

        # No handoff block created for successor yet
        self.assertNotIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

        # Attempted lease entry by successor Codex MUST be blocked
        successor_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="attempt lease",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            successor_request,
            queue_event_id="evt-codex-1",
            target_agent="Codex",
        )
        self.assertFalse(lease_ok, "Successor lease must be refused when dirty worktree preservation failed")
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

        # Repair: now simulate filesystem repair, next poll_workers cycle retries preservation and succeeds
        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            changed = supervisor.poll_workers(self.config, state)

        self.assertTrue(changed)
        self.assertEqual(sibling["status"], "failed")
        self.assertNotIn("reassigned_to", sibling)
        self.assertIsNone(sibling.get("pending_fence"))

        handoff_block = state["worker_worktrees"]["handoff_blocks"].get("TASK-SIBLING-001")
        self.assertIsNotNone(handoff_block)
        self.assertEqual(handoff_block.get("owner"), "Antigravity2")
        self.assertFalse(handoff_block.get("authorized_successor"))

        owner_request = self._owner_request()
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            owner_request,
            queue_event_id="evt-owner-2",
            target_agent="Antigravity2",
        )
        self.assertTrue(lease_ok, f"Owner lease must succeed after repair: {lease_err}")
        self.assertEqual(owner_request.metadata.get("worktree_continuation"), "sealed_owner_dirt")

    def test_authorized_successor_refuses_foreign_agent_or_unauthorized_owner(self) -> None:
        """Negative: Foreign agent cannot claim an authorized successor dirty worktree lease."""
        (self.worktree / "uncommitted.py").write_text("print('dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "original_owner": "Antigravity2",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex"}
        foreign_request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="attempt claim by third agent",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            foreign_request,
            task,
            target_agent="claude",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "not_same_owner")

        # Actual prepare_worker_workspace also refuses lease
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            foreign_request,
            queue_event_id="evt-foreign-1",
            target_agent="Claude",
        )
        self.assertFalse(lease_ok)
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_authorized_successor_refuses_reviewer_guard(self) -> None:
        """Reviewer guard: Reviewers must never inherit uncommitted dirty worktrees."""
        (self.worktree / "uncommitted.py").write_text("print('dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex", "reviewer": "Codex2"}
        reviewer_request = DeliveryRequest(
            agent_id="codex2",
            provider="codex2",
            delivery_mode="codex",
            message="review request",
            task_id="TASK-SIBLING-001",
            reason="review_ready_dispatch",
        )
        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            reviewer_request,
            task,
            target_agent="codex2",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "not_owner_execution")

        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            reviewer_request,
            queue_event_id="evt-reviewer-1",
            target_agent="Codex2",
        )
        self.assertFalse(lease_ok)
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_authorized_successor_refuses_helper_guard(self) -> None:
        """Helper guard: Helper claims must never inherit uncommitted dirty worktrees."""
        (self.worktree / "uncommitted.py").write_text("print('dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex"}
        helper_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="helper claim",
            task_id="TASK-SIBLING-001",
            reason="helper_claim",
        )
        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            helper_request,
            task,
            target_agent="codex",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "not_owner_execution")

        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            helper_request,
            queue_event_id="evt-helper-1",
            target_agent="Codex",
        )
        self.assertFalse(lease_ok)
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_authorized_successor_refuses_when_head_sha_drifted(self) -> None:
        """Negative: Lease continuation fails if HEAD SHA drifted since sealing."""
        (self.worktree / "uncommitted.py").write_text("print('dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex"}
        successor_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="resume",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )

        # Advance HEAD unexpectedly
        _git_run(self.worktree, "commit", "--allow-empty", "-m", "unexpected HEAD advance")

        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            successor_request,
            task,
            target_agent="codex",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "head_changed")

        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            successor_request,
            queue_event_id="evt-codex-1",
            target_agent="Codex",
        )
        self.assertFalse(lease_ok)
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_authorized_successor_refuses_when_dirt_fingerprint_drifted(self) -> None:
        """Negative: Lease continuation fails if dirty bytes or files drifted since sealing."""
        (self.worktree / "uncommitted.py").write_text("print('dirt v1')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex"}
        successor_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="resume",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )

        # Alter dirty content
        (self.worktree / "uncommitted.py").write_text("print('dirt tampered')\n", encoding="utf-8")

        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            successor_request,
            task,
            target_agent="codex",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "dirt_changed")

        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            successor_request,
            queue_event_id="evt-codex-1",
            target_agent="Codex",
        )
        self.assertFalse(lease_ok)
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_authorized_successor_refuses_when_branch_mismatched(self) -> None:
        """Negative: Lease continuation fails if branch does not match sealed workspace branch."""
        (self.worktree / "uncommitted.py").write_text("print('dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)
        state: dict[str, Any] = {
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Codex",
                        "authorized_successor": "Codex",
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": inspection.fingerprint,
                        "detail": inspection.detail,
                    }
                }
            }
        }
        task = {"id": "TASK-SIBLING-001", "owner": "Codex"}
        successor_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="resume",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        allowed, reason = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            successor_request,
            task,
            target_agent="codex",
            worktree_path=self.worktree,
            branch="task/FOREIGN-BRANCH",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "workspace_changed")

    def test_sibling_quota_fence_without_reassignment_allows_same_owner_continuation(self) -> None:
        """Same-owner: If no successor is reassigned, original owner retains sealed handoff block for later recovery."""
        (self.worktree / "same_owner_dirt.py").write_text("print('same owner dirt')\n", encoding="utf-8")
        inspection = inspect_worktree(self.worktree)

        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        quota_reason = "ERROR: Free daily quota has been reached."

        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, state["workers"]["run-trigger"], quota_reason
            )

        self.assertEqual(fenced, 1)
        sibling = state["workers"]["run-sibling"]
        self.assertEqual(sibling["status"], "failed")

        # Handoff block retained for original owner Antigravity2
        handoff_block = state["worker_worktrees"]["handoff_blocks"].get("TASK-SIBLING-001")
        self.assertIsNotNone(handoff_block)
        self.assertEqual(handoff_block.get("owner"), "Antigravity2")
        self.assertEqual(inspection.kind, "owner_dirty")
        self.assertEqual(handoff_block.get("dirt_fingerprint"), inspection.fingerprint)

        # Task owner remains Antigravity2
        task = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(task.get("owner"), "Antigravity2")

        # Original owner dispatched later is allowed continuation
        orig_request = DeliveryRequest(
            agent_id="antigravity2",
            provider="antigravity2",
            delivery_mode="antigravity",
            message="resume after cooldown",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
            self.config,
            state,
            orig_request,
            task,
            target_agent="antigravity2",
            worktree_path=self.worktree,
            branch="task/TASK-SIBLING-001",
        )
        self.assertTrue(allowed, f"Original owner must be allowed continuation: {detail}")

        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            orig_request,
            queue_event_id="evt-orig-1",
            target_agent="Antigravity2",
        )
        self.assertTrue(lease_ok, f"Original owner prepare_worker_workspace must succeed: {lease_err}")

    def test_clean_fence_permits_explicit_assignment_without_handoff_seal(self) -> None:
        clean_inspection = inspect_worktree(self.worktree)
        self.assertEqual(clean_inspection.kind, "clean")

        state: dict[str, Any] = {
            "workers": {
                "run-trigger": {
                    "run_id": "run-trigger",
                    "provider": "antigravity",
                    "agent_id": "antigravity",
                    "task_id": "TASK-TRIGGER-001",
                    "status": "running",
                    "pid": 999999,
                    "queue_event_id": "evt-trigger-1",
                },
                "run-sibling": {
                    "run_id": "run-sibling",
                    "provider": "antigravity2",
                    "agent_id": "antigravity2",
                    "task_id": "TASK-SIBLING-001",
                    "workspace_path": str(self.worktree.resolve()),
                    "workspace_branch": "task/TASK-SIBLING-001",
                    "workspace_mode": "isolated_worktree",
                    "reason": "owned_ready_dispatch",
                    "status": "running",
                    "pid": 999998,
                    "queue_event_id": "evt-sibling-1",
                },
            },
            "queue": {
                "events": {
                    "evt-trigger-1": {"status": "started", "task_id": "TASK-TRIGGER-001"},
                    "evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }
        quota_reason = "ERROR: Free daily quota has been reached."

        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True), \
             mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, state["workers"]["run-trigger"], quota_reason
            )

        self.assertEqual(fenced, 1)
        sibling = state["workers"]["run-sibling"]
        self.assertEqual(sibling["status"], "failed")
        self.assertNotIn("reassigned_to", sibling)
        task = worker_failure_policy.canonical_task_record(self.config, sibling["task_id"])
        self.assertEqual(task["owner"], "Antigravity2")
        with mock.patch("status_transition.sync_status_pipeline", return_value=True):
            self.assertTrue(worker_failure_policy.persist_task_reassignment(
                self.config, task_id=sibling["task_id"], new_owner="Codex",
                new_reviewer=task["reviewer"], message="Supervisor selected a new owner",
            ))

        # No handoff block created because worktree was clean
        self.assertNotIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

        successor_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="resume on clean worktree",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            successor_request,
            queue_event_id="evt-clean-1",
            target_agent="Codex",
        )
        self.assertTrue(lease_ok, f"Clean worktree prepare_worker_workspace must succeed: {lease_err}")

    def test_unrelated_or_noworkspace_failure_does_not_transfer_foreign_handoff_block(self) -> None:
        """Negative: An unrelated dispatch failure without matching workspace/run does not rewrite a prior owner's handoff seal."""
        foreign_content = "print('uncommitted work from prior owner Claude')\n"
        (self.worktree / "foreign_owner_dirt.py").write_text(foreign_content, encoding="utf-8")
        state: dict[str, Any] = {"workers": {}, "worker_worktrees": {"handoff_blocks": {}}}
        canonical_before = supervisor.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertEqual(canonical_before["owner"], "Antigravity2")

        prior_owner_task = dict(canonical_before, owner="Claude")
        prior_worker = {
            "run_id": "prior-claude-run",
            "provider": "claude",
            "agent_id": "claude",
            "task_id": "TASK-SIBLING-001",
            "status": "failed",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
        }
        preservation = worker_workspace.preserve_dead_worker_worktree(
            self.config,
            state,
            prior_worker,
            task=prior_owner_task,
            trigger="prior_owner_test",
        )
        self.assertTrue(preservation.preserved)
        prior_block = dict(state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"])
        self.assertEqual(prior_block["owner"], "Claude")
        self.assertEqual(prior_block["source_run_id"], "prior-claude-run")

        # Now canonical owner Antigravity2 experiences a dispatch failure without a workspace
        failure_worker = {
            "provider": "antigravity2",
            "agent_id": "antigravity2",
            "task_id": "TASK-SIBLING-001",
            "queue_event_id": "evt-failed-dispatch",
            "run_id": None,
            "retry_count": 0,
        }
        self.assertEqual(worker_failure_policy.record_task_failure_streak(
            state, failure_worker, "Daily quota reached", failure_kind="quota_terminal", config=self.config,
        ), 0)
        self.assertEqual(worker_failure_policy.pending_dispatch_failure(
            state, {"id": failure_worker["task_id"], "owner": "Antigravity2"}, "antigravity2",
        ), "evt-failed-dispatch")
        self.assertEqual(worker_failure_policy.canonical_task_record(
            self.config, failure_worker["task_id"])["owner"], "Antigravity2")
        after_block = state["worker_worktrees"]["handoff_blocks"]["TASK-SIBLING-001"]
        # Crucial check: Handoff block owner MUST NOT be rewritten to Codex
        self.assertEqual(after_block["owner"], "Claude")
        self.assertNotEqual(after_block.get("authorized_successor"), "Codex")

        # Codex attempting lease entry must be blocked (cannot adopt foreign/stale dirt)
        codex_request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="attempt lease after dispatch failure",
            task_id="TASK-SIBLING-001",
            reason="owned_ready_dispatch",
        )
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config,
            state,
            codex_request,
            queue_event_id="evt-codex-lease",
            target_agent="Codex",
        )
        self.assertFalse(lease_ok, "Successor must not lease foreign dirt after unauthenticated dispatch failure")
        self.assertIn("Cannot lease isolated worker worktree", str(lease_err or ""))

    def test_sibling_quota_fence_writer_process_tree_descendants_prevent_premature_settlement(self) -> None:
        """Process tree shutdown: Active descendant writer process with cwd outside worktree prevents settlement."""
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
        except Exception:
            pass

        readme = self.worktree / "README.md"
        readme.write_text("uncommitted original owner work\n", encoding="utf-8")

        parent_sock, child_sock = socket.socketpair()
        parent_sock.settimeout(8)
        runner = None
        writer_pid = None
        cli_pid = None
        writer_reaped = False

        runner_source = r'''
import json, os, signal, socket, sys
s = socket.socket(fileno=int(sys.argv[1]))
cli_pid = os.fork()
if cli_pid == 0:
    writer_pid = os.fork()
    if writer_pid == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        target = os.open(sys.argv[2], os.O_WRONLY | os.O_APPEND)
        os.chdir(sys.argv[3])
        s.sendall((json.dumps({'runner': os.getppid(), 'writer_pid': os.getpid(), 'cli_pid': os.getppid()}) + '\n').encode())
        if s.recv(1) == b'W':
            os.write(target, b'late original writer change after successor lease\n')
            os.fsync(target)
            s.sendall(b'written\n')
        os.close(target)
        os._exit(0)
    while True:
        signal.pause()
while True:
    signal.pause()
'''
        try:
            runner = subprocess.Popen(
                [sys.executable, "-c", runner_source, str(child_sock.fileno()), str(readme), str(self.root)],
                cwd=self.worktree,
                pass_fds=(child_sock.fileno(),),
                start_new_session=True,
            )
            child_sock.close()
            peer = parent_sock.makefile("rb")
            ready = json.loads(peer.readline())
            writer_pid = ready["writer_pid"]
            cli_pid = ready["cli_pid"]

            sibling = {
                "run_id": "run-sibling",
                "provider": "antigravity2",
                "agent_id": "antigravity2",
                "task_id": "TASK-SIBLING-001",
                "workspace_path": str(self.worktree.resolve()),
                "workspace_branch": "task/TASK-SIBLING-001",
                "workspace_mode": "isolated_worktree",
                "reason": "owned_ready_dispatch",
                "status": "running",
                "pid": runner.pid,
                "child_pid": cli_pid,
                "queue_event_id": "evt-sibling-1",
            }
            trigger = {
                "run_id": "run-trigger",
                "provider": "antigravity",
                "agent_id": "antigravity",
                "task_id": "TASK-TRIGGER-001",
                "status": "failed",
            }
            state = {
                "workers": {"run-sibling": sibling},
                "queue": {"events": {"evt-sibling-1": {"status": "started", "task_id": "TASK-SIBLING-001"}}},
                "worker_worktrees": {"handoff_blocks": {}},
            }

            detected_before = sorted(worker_failure_policy.worker_writer_pids(sibling))
            self.assertIn(writer_pid, detected_before)

            with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
                 mock.patch("status_transition.sync_status_pipeline", return_value=True):
                fenced = worker_failure_policy.fence_account_pool_workers(
                    self.config, state, trigger, "ERROR: Free daily quota has been reached."
                )
                self.assertEqual(fenced, 1)

                runner.wait(timeout=5)
                try:
                    os.waitpid(cli_pid, 0)
                except ChildProcessError:
                    pass

                # Runner and CLI exited, but grandchild writer ignored SIGTERM and is still alive
                self.assertTrue(supervisor.pid_is_alive(writer_pid))
                detected_after = sorted(worker_failure_policy.worker_writer_pids(sibling))
                self.assertIn(writer_pid, detected_after)
                self.assertTrue(worker_failure_policy.worker_writers_are_alive(sibling))

                # Poll must not settle sibling while writer is alive
                changed = supervisor.poll_workers(self.config, state)
                self.assertFalse(changed)
                self.assertEqual(sibling["status"], "running")
                self.assertIsNotNone(sibling.get("pending_fence"))
                self.assertNotIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

                # Release writer to complete its write and exit
                parent_sock.sendall(b"W")
                self.assertEqual(peer.readline().decode().strip(), "written")
                waited_pid, _ = os.waitpid(writer_pid, 0)
                writer_reaped = True

                # Now writer is dead, poll_workers should settle the sibling
                changed2 = supervisor.poll_workers(self.config, state)
                self.assertTrue(changed2)
                self.assertEqual(sibling["status"], "failed")
                self.assertNotIn("reassigned_to", sibling)
                self.assertIsNone(sibling.get("pending_fence"))
                self.assertIn("TASK-SIBLING-001", state.get("worker_worktrees", {}).get("handoff_blocks", {}))

                owner_request = self._owner_request()
                lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
                    self.config,
                    state,
                    owner_request,
                    queue_event_id="evt-owner-lease",
                    target_agent="Antigravity2",
                )
                self.assertTrue(lease_ok, f"Owner lease must succeed: {lease_err}")
                self.assertEqual(owner_request.metadata.get("worktree_continuation"), "sealed_owner_dirt")

                content = readme.read_text(encoding="utf-8")
                self.assertIn("uncommitted original owner work", content)
                self.assertIn("late original writer change after successor lease", content)
        finally:
            if writer_pid and not writer_reaped:
                try:
                    os.kill(writer_pid, signal.SIGKILL)
                    os.waitpid(writer_pid, 0)
                except (ProcessLookupError, ChildProcessError):
                    pass
            if runner and runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5)
            parent_sock.close()
            child_sock.close()

    def test_sibling_quota_fence_boot_reconciliation_pending_preservation_recovery(self) -> None:
        """Boot reconciliation: Pending fence survives boot under backup failure and recovers after repair."""
        dirty = self.worktree / "boot-probe-dirty.txt"
        dirty.write_text("original owner valuable content\n", encoding="utf-8")
        backup_root = self.root / ".orchestrator" / "worktree-dirt-backups"
        backup_root.parent.mkdir(parents=True, exist_ok=True)
        backup_root.write_text("obstruction: regular file prevents backup directory creation\n")

        sibling = {
            "run_id": "boot-probe-sibling",
            "provider": "antigravity2",
            "agent_id": "antigravity2",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-boot-probe-sibling",
        }
        trigger = {
            "run_id": "boot-probe-trigger",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-TRIGGER-001",
            "status": "failed",
        }
        state = {
            "workers": {sibling["run_id"]: sibling},
            "queue": {"events": {sibling["queue_event_id"]: {"status": "started", "task_id": sibling["task_id"]}}},
            "worker_worktrees": {"handoff_blocks": {}},
        }

        with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, trigger, "ERROR: Free daily quota has been reached."
            )
            self.assertEqual(fenced, 1)
            self.assertEqual(sibling["status"], "running")
            self.assertEqual(sibling["pending_fence"]["preservation_reason"], "backup_write_failed")

            # Persisted/reloaded state simulation
            state = json.loads(json.dumps(state))
            sibling = state["workers"]["boot-probe-sibling"]
            supervisor.reconcile_runtime_on_boot(self.config, state)
            self.assertEqual(sibling["status"], "running")
            self.assertTrue(sibling["pending_fence"]["preservation_failed"])

            # Remove obstruction
            backup_root.unlink()

            # First poll after repair
            changed = supervisor.poll_workers(self.config, state, provider_report={})
            self.assertTrue(changed)
            self.assertEqual(sibling["status"], "failed")
            self.assertIsNone(sibling.get("pending_fence"))
            self.assertIsNotNone(state["worker_worktrees"]["handoff_blocks"].get(sibling["task_id"]))

            owner_request = self._owner_request()
            lease_ok, lease_error = worker_workspace.prepare_worker_workspace(
                self.config, state, owner_request, queue_event_id="evt-boot-probe-owner", target_agent="Antigravity2"
            )
            self.assertTrue(lease_ok, f"Lease failed: {lease_error}")
            self.assertEqual(owner_request.metadata.get("worktree_continuation"), "sealed_owner_dirt")

    def test_cleared_fence_survives_save_load_merge_and_owner_continues(self) -> None:
        """Regression: pending_fence cleared by settlement must not be resurrected
        by the production save/load merge.  After save→reload, the successor must
        still obtain a valid sealed_owner_dirt lease without the fence being
        re-applied.
        """
        staged = self.worktree / "staged_fence_regression.py"
        staged.write_text("print('staged content for fence regression')\n", encoding="utf-8")
        _git_run(self.worktree, "add", "staged_fence_regression.py")
        inspection = inspect_worktree(self.worktree)
        self.assertNotEqual(inspection.kind, "clean")

        sibling = {
            "run_id": "run-fence-regression-sibling",
            "provider": "antigravity2",
            "agent_id": "antigravity2",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-fence-regression-1",
        }
        trigger = {
            "run_id": "run-fence-regression-trigger",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-TRIGGER-001",
            "status": "running",
            "pid": 999999,
            "queue_event_id": "evt-fence-regression-trigger",
        }
        state: dict[str, Any] = {
            "workers": {
                sibling["run_id"]: sibling,
                trigger["run_id"]: trigger,
            },
            "queue": {
                "events": {
                    sibling["queue_event_id"]: {"status": "started", "task_id": sibling["task_id"]},
                    trigger["queue_event_id"]: {"status": "started", "task_id": trigger["task_id"]},
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }

        with mock.patch.object(supervisor, "pid_is_alive", return_value=False), \
             mock.patch.object(supervisor, "terminate_worker_pid", return_value=True), \
             mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), \
             mock.patch("status_transition.sync_status_pipeline", return_value=True):
            fenced = worker_failure_policy.fence_account_pool_workers(
                self.config, state, trigger, "ERROR: Free daily quota has been reached."
            )
        self.assertEqual(fenced, 1)
        self.assertEqual(sibling["status"], "failed")
        # pending_fence must be cleared (None sentinel, not absent)
        self.assertIsNone(sibling.get("pending_fence"))
        self.assertIn("pending_fence", sibling, "pending_fence must be present as None sentinel, not popped")

        # Simulate a disk snapshot taken BEFORE the fence was cleared.
        # This is the race: disk has pending_fence={...}, memory has pending_fence=None.
        disk_snapshot = json.loads(json.dumps(sibling))
        disk_snapshot["pending_fence"] = {"pool_id": "antigravity_main", "reason": "stale disk snapshot"}

        # Exercise the production merge path.
        merged = runtime_state._merge_worker_record(disk_snapshot, sibling)

        # The merged record must NOT have a truthy pending_fence.
        self.assertFalse(
            isinstance(merged.get("pending_fence"), dict),
            f"Cleared pending_fence was resurrected by merge: {merged.get('pending_fence')}"
        )

        # Full save/load cycle: verify the merged state file content directly.
        # (After reload, the terminal worker is correctly pruned by
        # prune_worker_records since its queue event is terminal. We verify
        # the merge produced the correct disk content before pruning.)
        state_path = Path(self.config["paths"]["state_file"])
        # Write queue events to JSONL for save_runtime_state.
        eq_path = Path(self.config["paths"]["event_queue"])
        eq_entries = [
            json.dumps({"event_id": sibling["queue_event_id"], "task_id": sibling["task_id"]}),
            json.dumps({"event_id": trigger["queue_event_id"], "task_id": trigger["task_id"]}),
        ]
        eq_path.write_text("\n".join(eq_entries) + "\n", encoding="utf-8")
        # Write a disk state with the stale pending_fence.
        stale_disk_state = {
            "workers": {sibling["run_id"]: disk_snapshot},
            "queue": state.get("queue", {}),
        }
        state_path.write_text(json.dumps(stale_disk_state, default=str), encoding="utf-8")

        # Save the in-memory state (with pending_fence=None) over it.
        runtime_state.save_runtime_state(self.config, state)

        # Read the raw state file to verify the merge wrote pending_fence=None
        # (not the stale dict from disk).
        raw_saved = json.loads(state_path.read_text(encoding="utf-8"))
        saved_sibling = raw_saved.get("workers", {}).get(sibling["run_id"])
        self.assertIsNotNone(saved_sibling, "Sibling must be present in saved state file")
        self.assertFalse(
            isinstance(saved_sibling.get("pending_fence"), dict),
            f"After save, pending_fence was resurrected in state file: {saved_sibling.get('pending_fence')}"
        )

        owner_request = self._owner_request()
        lease_ok, lease_err = worker_workspace.prepare_worker_workspace(
            self.config, state, owner_request,
            queue_event_id="evt-fence-regression-successor", target_agent="Antigravity2"
        )
        self.assertTrue(lease_ok, f"Owner lease failed after fence clearance: {lease_err}")
        self.assertEqual(owner_request.metadata.get("worktree_continuation"), "sealed_owner_dirt")

    def test_live_writer_defers_settlement_and_keeps_seal(self) -> None:
        dirty = self.worktree / "trigger_writer_probe.py"
        dirty.write_text("print('original writer still running')\n", encoding="utf-8")
        _git_run(self.worktree, "add", "trigger_writer_probe.py")

        # Set TASK-SIBLING-001 owner to Antigravity so the trigger worker owns the task.
        status_data = json.loads(self.status_file.read_text(encoding="utf-8"))
        for t in status_data.get("tasks", []):
            if t["id"] == "TASK-SIBLING-001":
                t["owner"] = "Antigravity"
                t["status"] = "in_progress"
        self.status_file.write_text(json.dumps(status_data, indent=2), encoding="utf-8")

        trigger = {
            "run_id": "run-writer-alive-trigger",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-writer-alive-trigger",
        }
        state: dict[str, Any] = {
            "workers": {trigger["run_id"]: trigger},
            "queue": {"events": {trigger["queue_event_id"]: {"status": "started", "task_id": trigger["task_id"]}}},
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Antigravity",
                        "source_run_id": trigger["run_id"],
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": "test-fingerprint",
                    }
                }
            },
        }

        with mock.patch.object(worker_failure_policy, "worker_writers_are_alive", return_value=True):
            self.assertFalse(worker_failure_policy._settle_fenced_sibling_worker(
                self.config, state, trigger, "antigravity_main", "Quota exhausted"))
        self.assertTrue(trigger["pending_fence"])
        seal = state["worker_worktrees"]["handoff_blocks"][trigger["task_id"]]
        self.assertFalse(seal.get("authorized_successor"))
        self.assertEqual(seal["owner"], "Antigravity")
        self.assertEqual(worker_failure_policy.canonical_task_record(
            self.config, trigger["task_id"])["owner"], "Antigravity")

    def test_quota_trigger_fences_itself_while_its_own_writers_are_alive(self) -> None:
        """Regression: the quota-triggering run must fence itself, not hand off.

        `fence_account_pool_workers` skips the triggering run, so it was the one
        worker in the fenced pool whose canonical owner changed while its own
        writers were still mutating the worktree. The successor then received a
        lease whose dirt fingerprint no longer matched, and completing the queue
        event stopped any later poll from coming back for it. This exercises the
        real `poll_workers` quota branch rather than `maybe_reassign_...`
        directly, because that is the path the defect lived on.
        """
        # The trigger must still own its task, otherwise poll_workers reclaims it
        # through the "responsibility moved" path and never reaches the quota branch.
        status_data = json.loads(self.status_file.read_text(encoding="utf-8"))
        for task in status_data.get("tasks", []):
            if task["id"] == "TASK-SIBLING-001":
                task["owner"] = "Antigravity"
                task["status"] = "in_progress"
        self.status_file.write_text(json.dumps(status_data, indent=2), encoding="utf-8")

        trigger = {
            "run_id": "run-quota-trigger-self",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-quota-trigger-self",
        }
        state: dict[str, Any] = {
            "workers": {trigger["run_id"]: trigger},
            "queue": {
                "events": {
                    trigger["queue_event_id"]: {
                        "status": "started",
                        "task_id": trigger["task_id"],
                    }
                }
            },
            "worker_worktrees": {"handoff_blocks": {}},
        }

        # poll_workers and the helpers it calls copy supervisor bindings into
        # these modules via _sync_supervisor_scope. Patching only the source
        # leaves copied mocks alive after the context exits (including the real
        # failure detector used by the stream-session tests).
        modules = (
            supervisor, worker_failure_policy, supervisor.worker_lifecycle,
            worker_workspace, supervisor.dispatch_engine,
        )
        overrides = {
            "detect_worker_failure": mock.Mock(return_value="ERROR: You've hit your usage limit."),
            "worker_writers_are_alive": mock.Mock(return_value=True),
            "terminate_worker_writers": mock.Mock(return_value=False),
            "sync_status_pipeline": mock.Mock(return_value=True),
        }
        original_bindings = {
            module: {name: getattr(module, name, mock.sentinel.absent) for name in overrides}
            for module in modules
        }
        with ExitStack() as stack:
            for module in modules:
                stack.enter_context(mock.patch.multiple(module, create=True, **overrides))
            stack.enter_context(mock.patch("status_transition.sync_status_pipeline", return_value=True))
            supervisor.poll_workers(self.config, state, provider_report={})

        for module, bindings in original_bindings.items():
            for name, original in bindings.items():
                with self.subTest(module=module.__name__, binding=name):
                    self.assertIs(getattr(module, name, mock.sentinel.absent), original)
        self.assertNotIsInstance(worker_failure_policy.detect_worker_failure, mock.Mock)

        self.assertIsNotNone(
            trigger.get("pending_fence"),
            "Quota-triggering run must fence itself while its writers are alive",
        )
        self.assertNotEqual(
            trigger.get("status"),
            "reassigned",
            "Canonical responsibility must not move while the writers are alive",
        )
        self.assertNotEqual(
            state["queue"]["events"][trigger["queue_event_id"]].get("status"),
            "completed",
            "Completing the queue event strands the run: no later poll recovers it",
        )
        self.assertNotIn(
            "TASK-SIBLING-001",
            state["worker_worktrees"]["handoff_blocks"],
            "No seal may be granted to a successor while the original writers run",
        )

    def test_stopped_writers_allow_resealing_without_implicit_transfer(self) -> None:
        dirty = self.worktree / "writer_stopped_probe.py"
        dirty.write_text("print('writer will be stopped')\n", encoding="utf-8")
        _git_run(self.worktree, "add", "writer_stopped_probe.py")

        # Set TASK-SIBLING-001 owner to Antigravity so the trigger worker owns the task.
        status_data = json.loads(self.status_file.read_text(encoding="utf-8"))
        for t in status_data.get("tasks", []):
            if t["id"] == "TASK-SIBLING-001":
                t["owner"] = "Antigravity"
                t["status"] = "in_progress"
        self.status_file.write_text(json.dumps(status_data, indent=2), encoding="utf-8")

        trigger = {
            "run_id": "run-writer-stopped-trigger",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-writer-stopped-trigger",
        }
        state: dict[str, Any] = {
            "workers": {trigger["run_id"]: trigger},
            "queue": {"events": {trigger["queue_event_id"]: {"status": "started", "task_id": trigger["task_id"]}}},
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Antigravity",
                        "source_run_id": trigger["run_id"],
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": "test-fingerprint",
                    }
                }
            },
        }

        with mock.patch.object(worker_failure_policy, "worker_writers_are_alive", return_value=False):
            self.assertTrue(worker_failure_policy._settle_fenced_sibling_worker(
                self.config, state, trigger, "antigravity_main", "Quota exhausted"))
        self.assertEqual(trigger["status"], "failed")
        self.assertIsNone(trigger["pending_fence"])
        seal = state["worker_worktrees"]["handoff_blocks"][trigger["task_id"]]
        self.assertEqual(seal["owner"], "Antigravity")
        self.assertFalse(seal.get("authorized_successor"))
        self.assertEqual(seal["dirt_fingerprint"], inspect_worktree(self.worktree).fingerprint)
        self.assertEqual(seal["source_run_id"], trigger["run_id"])

    def test_handoff_authorization_persists_atomically_with_actor_change(self) -> None:
        """Regression: handoff authorization must be committed atomically with
        the canonical actor change.  After save/load, the authorization record
        must be recoverable from the task record even if in-memory seal was lost.
        """
        dirty = self.worktree / "crash_handoff_probe.py"
        dirty.write_text("print('crash probe')\n", encoding="utf-8")
        _git_run(self.worktree, "add", "crash_handoff_probe.py")

        # Set TASK-SIBLING-001 owner to Antigravity so the trigger worker owns the task.
        status_data = json.loads(self.status_file.read_text(encoding="utf-8"))
        for t in status_data.get("tasks", []):
            if t["id"] == "TASK-SIBLING-001":
                t["owner"] = "Antigravity"
                t["status"] = "in_progress"
        self.status_file.write_text(json.dumps(status_data, indent=2), encoding="utf-8")

        trigger = {
            "run_id": "run-crash-handoff-trigger",
            "provider": "antigravity",
            "agent_id": "antigravity",
            "task_id": "TASK-SIBLING-001",
            "workspace_path": str(self.worktree.resolve()),
            "workspace_branch": "task/TASK-SIBLING-001",
            "workspace_mode": "isolated_worktree",
            "reason": "owned_ready_dispatch",
            "status": "running",
            "pid": None,
            "queue_event_id": "evt-crash-handoff-trigger",
        }
        state: dict[str, Any] = {
            "workers": {trigger["run_id"]: trigger},
            "queue": {"events": {trigger["queue_event_id"]: {"status": "started", "task_id": trigger["task_id"]}}},
            "worker_worktrees": {
                "handoff_blocks": {
                    "TASK-SIBLING-001": {
                        "owner": "Antigravity",
                        "source_run_id": trigger["run_id"],
                        "workspace_path": str(self.worktree.resolve()),
                        "workspace_branch": "task/TASK-SIBLING-001",
                        "head_sha": self.head_sha,
                        "dirt_fingerprint": "test-fingerprint",
                    }
                }
            },
        }

        reassigned_to = "Codex"
        task = worker_failure_policy.canonical_task_record(self.config, trigger["task_id"])
        authorization = dict(state["worker_worktrees"]["handoff_blocks"][trigger["task_id"]],
                             transferred_from=task["owner"], authorized_successor=reassigned_to,
                             dirt_fingerprint=inspect_worktree(self.worktree).fingerprint)
        with mock.patch("status_transition.sync_status_pipeline", return_value=True):
            self.assertTrue(worker_failure_policy.persist_task_reassignment(
                self.config, task_id=trigger["task_id"], new_owner=reassigned_to,
                new_reviewer=task["reviewer"], message="Supervisor authorized handoff",
                task_updates={"handoff_authorization": authorization},
            ))

        # Read the canonical task record after the reassignment was persisted.
        canonical = worker_failure_policy.canonical_task_record(self.config, "TASK-SIBLING-001")
        self.assertIsNotNone(canonical)
        self.assertEqual(canonical.get("owner"), reassigned_to)

        # handoff_authorization must be present in the persisted task record
        # because it was written atomically with the actor change.
        auth = canonical.get("handoff_authorization")
        self.assertIsNotNone(
            auth,
            "handoff_authorization must be persisted alongside the canonical actor change"
        )
        self.assertEqual(auth.get("authorized_successor"), reassigned_to)
        self.assertEqual(auth.get("transferred_from"), "Antigravity")
        self.assertEqual(auth.get("source_run_id"), trigger["run_id"])

        # Simulate crash recovery: reload the canonical status from disk and
        # verify the authorization is recoverable without in-memory seal.
        reloaded_status = json.loads(self.status_file.read_text(encoding="utf-8"))
        reloaded_task = next(
            (t for t in reloaded_status.get("tasks", []) if t.get("id") == "TASK-SIBLING-001"),
            None,
        )
        self.assertIsNotNone(reloaded_task)
        self.assertEqual(reloaded_task.get("owner"), reassigned_to)
        reloaded_auth = reloaded_task.get("handoff_authorization")
        self.assertIsNotNone(
            reloaded_auth,
            "After crash + reload, handoff_authorization must be present in the task record"
        )
        self.assertEqual(reloaded_auth.get("authorized_successor"), reassigned_to)


class AgyBackgroundExitRecoveryTests(unittest.TestCase):
    """Regression tests for agy background task termination, snapshot stability, and failure classification."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.status_file = Path(self.tmpdir.name) / "ai-status.json"
        self.status_file.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        self.config: dict[str, Any] = {
            "paths": {
                "status_file": str(self.status_file),
                "activity_log": str(Path(self.tmpdir.name) / "activity.jsonl"),
            },
            "worker_retry": {
                "max_attempts": 3,
                "transient_error_patterns": ["retryablequotaerror", "resource_exhausted"],
            },
            "provider_guardrails": {
                "pause_on_capacity_failure": True,
                "pause_on_auth_failure": True,
                "generic_exit_reassign_after": 2,
            },
            "providers": {
                "antigravity": {"dispatch_group": "antigravity"},
                "codex": {"dispatch_group": "codex"},
                "claude": {"dispatch_group": "claude"},
            },
            "agents": {
                "antigravity": {"display_name": "Antigravity", "provider": "antigravity", "account_pool": "antigravity"},
                "antigravity2": {"display_name": "Antigravity2", "provider": "antigravity", "account_pool": "antigravity"},
                "antigravity3": {"display_name": "Antigravity3", "provider": "antigravity", "account_pool": "antigravity"},
                "antigravity7": {"display_name": "Antigravity7", "provider": "antigravity", "account_pool": "antigravity"},
                "codex": {"display_name": "Codex", "provider": "codex", "account_pool": "codex"},
                "codex2": {"display_name": "Codex2", "provider": "codex", "account_pool": "codex"},
                "claude": {"display_name": "Claude", "provider": "claude", "account_pool": "claude"},
            },
            "account_pools": {
                "antigravity": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["antigravity"],
                },
                "codex": {
                    "enabled": True,
                    "max_concurrent": 2,
                    "providers": ["codex"],
                },
            },
            "worker_reassignment": {
                "enabled": True,
                "after_attempts": 2,
                "reassign_on_terminal_failure": True,
                "eligible_statuses": ["todo", "in_progress", "review", "review_approved"],
            },
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _make_worker_log(self, text: str) -> tuple[tempfile.TemporaryDirectory, dict[str, Any]]:
        tmpdir = tempfile.TemporaryDirectory()
        log_path = Path(tmpdir.name) / "worker.log"
        log_path.write_text(text, encoding="utf-8")
        worker = {
            "run_id": "run-agy-test-001",
            "task_id": "ODP-AGY-BACKGROUND-EXIT-RECOVERY-001",
            "provider": "antigravity",
            "agent_id": "Antigravity7",
            "log_path": str(log_path),
            "pid": 999999,
        }
        return tmpdir, worker

    def test_worker_with_terminated_background_tasks_is_interrupted_not_success(self) -> None:
        """A worker exiting 0 whose log contains background task termination must be detected as interrupted failure."""
        log_text = (
            "I have launched the test command and am waiting for it to complete.\n"
            "root agent idle; waiting up to 5s for 1 background task(s)\n"
            "terminating 1 background task(s) on exit\n"
        )
        tmpdir, worker = self._make_worker_log(log_text)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertTrue(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertFalse(worker_failure_policy.worker_log_scan_should_be_skipped(worker))

            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            self.assertIn("agy background lifecycle interrupted:", reason)

            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "interrupted")
            self.assertTrue(failure.get("transient"))
            self.assertTrue(worker_failure_policy.is_interrupted_failure_kind(failure.get("kind")))
            self.assertFalse(worker_failure_policy.should_pause_dispatch_for_failure_kind(failure.get("kind")))
        finally:
            tmpdir.cleanup()

    def test_stream_session_errors_are_authoritative_but_tool_quotes_are_not(self) -> None:
        for error in ("authentication failed", "quota exceeded", "You have exhausted your capacity on this model."):
            with self.subTest(error=error):
                tmpdir, worker = self._make_worker_log(json.dumps({
                    "event": "result", "result": {"status": "ERROR", "error": error},
                }) + "\n")
                try:
                    worker.update(runner_status="failed", exit_code=1)
                    reason = worker_failure_policy.detect_worker_failure(worker)
                    self.assertEqual(reason, "Error: " + error)
                finally:
                    tmpdir.cleanup()
        for event in (
            {"event": "step_update", "step_update": {"tool_info": {"output": "quota exceeded"}}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "Earlier log: quota exceeded"}},
        ):
            tmpdir, worker = self._make_worker_log(json.dumps(event) + "\n")
            try:
                worker.update(runner_status="failed", exit_code=1)
                self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
            finally:
                tmpdir.cleanup()

    def test_absent_or_invalid_session_receipt_preserves_legacy_authority(self) -> None:
        marker = Path(self.tmpdir.name) / 'runner.json'
        session = Path(str(marker) + '.agy.json')
        log = Path(self.tmpdir.name) / 'legacy.log'
        for content in (None, '{broken', '[]', 'null', '"scalar"'):
            with self.subTest(content=content):
                session.unlink(missing_ok=True)
                if content is not None:
                    session.write_text(content)
                log.write_text('')
                worker = {'provider': 'antigravity', 'status': 'running',
                          'runner_status': 'failed', 'exit_code': 75,
                          'runner_status_path': str(marker), 'log_path': str(log)}
                self.assertFalse(supervisor.is_structured_successful_worker(worker))
                worker.update(runner_status='completed', exit_code=0)
                self.assertTrue(supervisor.is_structured_successful_worker(worker))
                log.write_text('terminating 1 background task(s) on exit\n')
                self.assertFalse(supervisor.is_structured_successful_worker(worker))
                self.assertIn('agy background lifecycle interrupted', supervisor.detect_worker_failure(worker))
        session.unlink()
        session.mkdir()  # Unreadable as a receipt: IsADirectoryError.
        self.assertTrue(supervisor.worker_has_terminated_background_tasks(worker))

    def test_stream_receipt_overrides_prose_but_not_other_providers(self) -> None:
        marker = Path(self.tmpdir.name) / "runner.json"
        session = Path(str(marker) + ".agy.json")
        session.write_text(json.dumps({"transport": "agy_stream_json", "status": "interrupted"}))
        worker = {"provider": "antigravity", "runner_status_path": str(marker),
                  "runner_status": "completed", "exit_code": 0}
        self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
        reason = worker_failure_policy.detect_worker_failure(worker)
        self.assertEqual(worker_failure_policy.classify_worker_failure(self.config, worker, reason)["kind"], "interrupted")
        worker["provider"] = "codex"
        self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))

    def test_other_provider_quoting_plain_agy_marker_is_success(self) -> None:
        tmpdir, worker = self._make_worker_log("terminating 1 background task(s) on exit\n")
        try:
            worker.update(provider="codex", runner_status="completed", exit_code=0)
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

    def test_dirty_handoff_budget_survives_owner_alias_change(self) -> None:
        state = {}
        worker = {"task_id": "TASK-ALIAS-DIRT", "run_id": "first"}
        task = {"owner": "Antigravity"}
        seal = worker_workspace.WorkerHandoffSeal(
            accepted=False, reason="owner_dirty", detail="unchanged file",
            head_sha="a" * 40, dirt_fingerprint="same-dirt",
        )
        for i, owner in enumerate(("Antigravity", "Antigravity2", "Antigravity3"), 1):
            task["owner"] = owner
            worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, seal)
            self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-ALIAS-DIRT"]["rejection_count"], i)
        changed = seal._replace(head_sha="b" * 40)
        worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, changed)
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-ALIAS-DIRT"]["rejection_count"], 1)

    def test_task_progress_snapshot_ignores_ephemeral_fields_and_notes(self) -> None:
        """task_progress_snapshot must only track durable progress (head, pr_url, artifacts), not notes or assignments."""
        task_dispatched = {
            "id": "TASK-TEST-001",
            "head": "a" * 40,
            "status": "todo",
            "owner": "Antigravity7",
            "reviewer": "Codex2",
            "priority": "P1",
            "title": "Old title",
            "task_class": "ops",
            "review_reopen_count": 0,
            "review_churn_reassigned_at_count": 0,
            "next": "Waiting for worker to start.",
        }
        task_autostarted_with_note = {
            "id": "TASK-TEST-001",
            "head": "a" * 40,
            "status": "in_progress",
            "owner": "Antigravity2",
            "reviewer": "Codex",
            "priority": "P2",
            "title": "New title",
            "task_class": "feature",
            "review_reopen_count": 1,
            "review_churn_reassigned_at_count": 1,
            "next": "Supervisor auto-started TASK-TEST-001 after successful dispatch.",
        }
        snap_disp = worker_failure_policy.task_progress_snapshot(task_dispatched)
        snap_curr = worker_failure_policy.task_progress_snapshot(task_autostarted_with_note)
        self.assertEqual(snap_disp, snap_curr)
        self.assertEqual(
            worker_failure_policy.task_progress_fingerprint(task_dispatched),
            worker_failure_policy.task_progress_fingerprint(task_autostarted_with_note),
        )

        worker = {
            "request_snapshot": {
                "reason": "owned_in_progress_dispatch",
                "metadata": {"task": task_dispatched},
            }
        }
        outcome = worker_failure_policy.successful_worker_exit_outcome(
            worker,
            task_autostarted_with_note,
            terminal_statuses={"done", "review_approved"},
        )
        self.assertEqual(outcome, "no_progress")

    def test_task_progress_snapshot_detects_head_pr_and_artifact_advancement(self) -> None:
        """Durable changes like new git HEAD, PR URL, or artifacts must yield incremental_progress."""
        task_dispatched = {
            "id": "TASK-TEST-001",
            "head": "a" * 40,
            "status": "in_progress",
        }
        worker = {
            "request_snapshot": {
                "reason": "owned_in_progress_dispatch",
                "metadata": {"task": task_dispatched},
            }
        }

        # Case 1: New commit HEAD (e.g. anchor commit)
        task_new_head = {"id": "TASK-TEST-001", "head": "b" * 40, "status": "in_progress"}
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                worker, task_new_head, terminal_statuses={"done", "review_approved"}
            ),
            "incremental_progress",
        )

        # Case 2: New PR URL
        task_new_pr = {
            "id": "TASK-TEST-001",
            "head": "a" * 40,
            "status": "in_progress",
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/999",
        }
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                worker, task_new_pr, terminal_statuses={"done", "review_approved"}
            ),
            "incremental_progress",
        )

        # Case 3: New artifact
        task_new_artifact = {
            "id": "TASK-TEST-001",
            "head": "a" * 40,
            "status": "in_progress",
            "artifacts": ["services/new_feature.py"],
        }
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                worker, task_new_artifact, terminal_statuses={"done", "review_approved"}
            ),
            "incremental_progress",
        )

    def test_subcommand_outcomes_and_classifications(self) -> None:
        """Verify short success, >5s success, nonzero exit, and cancellation classification."""
        # 1. Short command success
        short_success_log = "Running quick check...\nCheck completed successfully in 0.4s.\n"
        tmpdir, worker = self._make_worker_log(short_success_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertFalse(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

        # 2. >5s command success (e.g. 25s test suite)
        long_success_log = (
            "Running full test suite...\n"
            "manage_task(Action=status) -> RUNNING\n"
            "manage_task(Action=status) -> DONE\n"
            "77 passed, 20 subtests passed in 25.23s\n"
        )
        tmpdir, worker = self._make_worker_log(long_success_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertFalse(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

        # 3. Nonzero exit
        nonzero_log = "Running test suite...\nError: test execution failed with exit code 1\n"
        tmpdir, worker = self._make_worker_log(nonzero_log)
        try:
            worker["exit_code"] = 1
            worker["runner_status"] = "failed"
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            self.assertIn("Error: test execution failed", reason)
        finally:
            tmpdir.cleanup()

        # 4. Context canceled / background task terminated on exit
        canceled_log = (
            "Running long command...\n"
            "root agent idle; waiting up to 5s for 1 background task(s)\n"
            "terminating 1 background task(s) on exit\n"
        )
        tmpdir, worker = self._make_worker_log(canceled_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertTrue(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "interrupted")
            self.assertTrue(failure.get("transient"))
        finally:
            tmpdir.cleanup()

    def test_successful_worker_exit_outcome_review_and_lifecycle_decisions(self) -> None:
        """Verify review decisions, owner-to-review transitions, and terminal lifecycle completions."""
        review_worker = {
            "request_snapshot": {
                "reason": "status:review",
                "metadata": {"task": {"id": "TASK-REV-001", "status": "review"}},
            }
        }
        # Reviewer reopens to in_progress -> review_decided
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                review_worker,
                {"id": "TASK-REV-001", "status": "in_progress"},
                terminal_statuses={"done", "review_approved"},
            ),
            "review_decided",
        )
        # Reviewer blocks task -> review_decided
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                review_worker,
                {"id": "TASK-REV-001", "status": "blocked"},
                terminal_statuses={"done", "review_approved"},
            ),
            "review_decided",
        )
        # Reviewer leaves task in review (no decision) -> no_progress
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                review_worker,
                {"id": "TASK-REV-001", "status": "review"},
                terminal_statuses={"done", "review_approved"},
            ),
            "no_progress",
        )

        owner_worker = {
            "request_snapshot": {
                "reason": "owned_in_progress_dispatch",
                "metadata": {"task": {"id": "TASK-OWN-001", "status": "in_progress"}},
            }
        }
        # Owner submits to review -> lifecycle_complete
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                owner_worker,
                {"id": "TASK-OWN-001", "status": "review"},
                terminal_statuses={"done", "review_approved"},
            ),
            "lifecycle_complete",
        )
        # Owner reaches review_approved -> lifecycle_complete
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                owner_worker,
                {"id": "TASK-OWN-001", "status": "review_approved"},
                terminal_statuses={"done", "review_approved"},
            ),
            "lifecycle_complete",
        )
        # Owner reaches done -> lifecycle_complete
        self.assertEqual(
            worker_failure_policy.successful_worker_exit_outcome(
                owner_worker,
                {"id": "TASK-OWN-001", "status": "done"},
                terminal_statuses={"done", "review_approved"},
            ),
            "lifecycle_complete",
        )

    def test_real_subcommand_lifecycle_and_duration_receipts(self) -> None:
        """Run real subprocess commands via worker_runner to verify exit code, duration, and terminal receipts."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            heartbeat_path = temp_path / "heartbeat.json"
            status_path = temp_path / "status.json"

            # 1. Real short command success
            cmd_short = [sys.executable, "-c", "import sys, time; time.sleep(0.05); sys.exit(0)"]
            ret = worker_runner.main([
                "--run-id", "test-run-short",
                "--heartbeat-path", str(heartbeat_path),
                "--status-path", str(status_path),
                "--heartbeat-interval-seconds", "1.0",
                "--", *cmd_short,
            ])
            self.assertEqual(ret, 0)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status.get("status"), "completed")
            self.assertEqual(status.get("exit_code"), 0)
            self.assertIsNotNone(status.get("duration_seconds"))
            self.assertGreaterEqual(status.get("duration_seconds", 0), 0.04)

            # 2. Real >5s command success
            cmd_long = [sys.executable, "-c", "import sys, time; time.sleep(5.1); sys.exit(0)"]
            ret = worker_runner.main([
                "--run-id", "test-run-long",
                "--heartbeat-path", str(heartbeat_path),
                "--status-path", str(status_path),
                "--heartbeat-interval-seconds", "1.0",
                "--", *cmd_long,
            ])
            self.assertEqual(ret, 0)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status.get("status"), "completed")
            self.assertEqual(status.get("exit_code"), 0)
            self.assertGreaterEqual(status.get("duration_seconds", 0), 5.0)

            # 3. Real nonzero exit command
            cmd_fail = [sys.executable, "-c", "import sys, time; time.sleep(0.05); sys.exit(42)"]
            ret = worker_runner.main([
                "--run-id", "test-run-fail",
                "--heartbeat-path", str(heartbeat_path),
                "--status-path", str(status_path),
                "--heartbeat-interval-seconds", "1.0",
                "--", *cmd_fail,
            ])
            self.assertEqual(ret, 42)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status.get("status"), "failed")
            self.assertEqual(status.get("exit_code"), 42)

    def test_log_quotation_provenance_filtering(self) -> None:
        """Verify user/tool/fixture quotations of termination markers do not override real structured success."""
        # 1. Log with user JSON record quoting background task termination
        user_quoted_log = (
            '{"type": "user", "message": {"role": "user", "content": "Fix: terminating 1 background task(s) on exit"}}\n'
            '{"type": "assistant", "message": {"role": "assistant", "content": "I fixed the issue."}}\n'
        )
        tmpdir, worker = self._make_worker_log(user_quoted_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            # Provenance filtering ignores user quotation
            self.assertFalse(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

        # 2. Log with tool command output quoting termination marker
        tool_quoted_log = (
            "exited 0 in 1.2s:\n"
            "stdout: log shows terminating 2 background task(s) on exit in old test run\n"
        )
        tmpdir, worker = self._make_worker_log(tool_quoted_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertFalse(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertTrue(worker_failure_policy.is_structured_successful_worker(worker))
            self.assertIsNone(worker_failure_policy.detect_worker_failure(worker))
        finally:
            tmpdir.cleanup()

        # 3. Real authoritative CLI background task termination line
        real_termination_log = (
            "root agent idle; waiting up to 5s for 1 background task(s)\n"
            "terminating 1 background task(s) on exit\n"
        )
        tmpdir, worker = self._make_worker_log(real_termination_log)
        try:
            worker["exit_code"] = 0
            worker["runner_status"] = "completed"
            self.assertTrue(worker_failure_policy.worker_has_terminated_background_tasks(worker))
            self.assertFalse(worker_failure_policy.is_structured_successful_worker(worker))
            reason = worker_failure_policy.detect_worker_failure(worker)
            self.assertIsNotNone(reason)
            failure = worker_failure_policy.classify_worker_failure(self.config, worker, reason)
            self.assertEqual(failure.get("kind"), "interrupted")
            self.assertTrue(failure.get("transient"))
        finally:
            tmpdir.cleanup()

    def test_legacy_due_retries_cannot_start_children_across_restart(self) -> None:
        self.config['paths'].update(state_file=str(Path(self.tmpdir.name) / 'state.json'),
                                    event_queue=str(Path(self.tmpdir.name) / 'queue.jsonl'),
                                    approval_queue=str(Path(self.tmpdir.name) / 'approvals.json'))
        board = {'tasks': [{'id': f'TASK-RETRY-{index}', 'owner': 'Antigravity', 'reviewer': 'Codex2',
                            'status': 'in_progress'} for index in range(2)]}
        state = {'workers': {}}
        for index in range(2):
            request = DeliveryRequest(agent_id='antigravity', provider='antigravity',
                                      delivery_mode='antigravity', message='fixture',
                                      task_id=f'TASK-RETRY-{index}', reason='owned_in_progress_dispatch')
            event_id = f'event-{index}'
            runtime_state.enqueue_event(self.config, {
                'event_id': event_id, 'target_agent': 'antigravity', 'provider': 'antigravity',
                'task_id': request.task_id, 'reason': request.reason, 'message': request.message})
            state['workers'][f'parent-{index}'] = {
                'run_id': f'parent-{index}', 'provider': 'antigravity',
                'task_id': request.task_id, 'queue_event_id': event_id,
                'request_snapshot': supervisor.request_snapshot(request),
                'status': 'retry_backoff', 'retry_count': 1, 'attempt_count': 1,
                'next_retry_at': '2000-01-01T00:00:00Z',
            }
            state.setdefault("queue", {}).setdefault("events", {})[event_id] = {
                "status": "retry_backoff", "run_id": f"parent-{index}", "lease_owner": f"parent-{index}",
                "task_id": request.task_id, "attempt_count": 1,
            }
        with (
            mock.patch.object(supervisor, 'build_adapter') as adapter,
            mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='fixture'),
            mock.patch.object(supervisor, 'save_runtime_state', side_effect=runtime_state.save_runtime_state),
            mock.patch.object(supervisor, 'write_activity_log'),
            mock.patch.object(supervisor, 'record_worker_runtime_measurement'),
            mock.patch.object(supervisor, 'load_status', return_value=board),
        ):
            self.status_file.write_text(json.dumps(board), encoding="utf-8")
            with mock.patch.object(supervisor, 'load_approval_state', return_value={'pending': [], 'history': []}):
                for _ in range(3):
                    supervisor.poll_workers(self.config, state, {})
                    runtime_state.save_runtime_state(self.config, state)
                    state = runtime_state.load_runtime_state(self.config)
                    adapter.assert_not_called()
                    for index, task in enumerate(board["tasks"]):
                        self.assertEqual(worker_failure_policy.pending_dispatch_failure(
                            state, task, "antigravity", config=self.config,
                        ), f"parent-{index}")

    def test_real_launch_receipts_survive_alias_changes_and_restart(self) -> None:
        from types import SimpleNamespace

        from adapters.base import DeliveryResult

        task = {'id': 'TASK-RETRY-CHAIN', 'owner': 'Antigravity',
                'reviewer': 'Codex2', 'status': 'in_progress'}
        aliases = ['antigravity', 'antigravity2', 'antigravity3']
        self.config['worker_retry'].update(max_attempts=2, fallback_mode='file_inbox')
        self.config['paths'].update(state_file=str(Path(self.tmpdir.name) / 'state.json'),
                                    event_queue=str(Path(self.tmpdir.name) / 'queue.jsonl'),
                                    approval_queue=str(Path(self.tmpdir.name) / 'approvals.json'))
        for agent in self.config['agents'].values():
            agent['adapter'] = 'antigravity'
        for alias in aliases:
            runtime_state.enqueue_event(self.config, {
                'event_id': f'event-{alias}', 'target_agent': alias, 'provider': 'antigravity',
                'task_id': task['id'], 'reason': 'owned_in_progress_dispatch', 'message': 'fixture'})
        state = {'workers': {}}
        private_detail = 'provider-output-fixture-only'
        reason = f'agy background lifecycle interrupted: command_exit_unknown {private_detail}'
        deliveries = []

        def deliver(request, mode):
            deliveries.append(request.agent_id)
            return DeliveryResult(ok=True, adapter=mode, mode=mode,
                                  target='fixture', auto_delivered=mode != 'file_inbox',
                                  manual_confirmation_required=mode == 'file_inbox',
                                  run_id=f'run-{len(deliveries)}')

        with (
            mock.patch.object(supervisor, 'build_adapter', side_effect=lambda mode, **kw:
                              SimpleNamespace(deliver=lambda req: deliver(req, mode))),
            mock.patch.object(supervisor, 'provider_auth_identity_hash', return_value='fixture'),
            mock.patch.object(supervisor, 'save_runtime_state', side_effect=runtime_state.save_runtime_state),
            mock.patch.object(supervisor, 'write_activity_log') as activity,
            mock.patch.object(supervisor, 'record_worker_runtime_measurement'),
            mock.patch.object(supervisor, 'load_status', return_value={'tasks': [task]}),
        ):
            for alias in aliases:
                task["owner"] = alias.capitalize()
                task.pop("supervisor_retry", None)
                self.assertIsNone(worker_failure_policy.pending_dispatch_failure(
                    state, task, alias, config=self.config))
                task['status'] = 'in_progress'
                request = DeliveryRequest(agent_id=alias, provider='antigravity',
                                          delivery_mode='antigravity', message='fixture',
                                          task_id=task["id"], reason="owned_in_progress_dispatch",
                                          metadata={"task": dict(task)})
                ok, run_id, _ = supervisor.start_worker_for_request(
                    self.config, state, {}, request, queue_event_id=f'event-{alias}',
                    attempt_count=1, event_id_for_log=None)
                self.assertTrue(ok)
                worker = state["workers"][run_id]
                worker_failure_policy.record_task_failure_streak(
                    state, worker, reason, failure_kind="interrupted", config=self.config)
                worker["status"] = "failed"
                supervisor.finalize_queue_event_record(self.config, state, worker, "failed")
                runtime_state.save_runtime_state(self.config, state)
                state = runtime_state.load_runtime_state(self.config)
                for proof in (None, "unrelated", run_id):
                    task["supervisor_retry"] = proof
                    pending = worker_failure_policy.pending_dispatch_failure(
                        state, task, alias, config=self.config)
                    self.assertEqual(pending, None if proof == run_id else run_id)
                self.assertNotIn(private_detail, str(activity.call_args_list))
            self.assertEqual(deliveries, aliases)
            for n, alias in enumerate(aliases, start=1):
                task.update(owner=alias.capitalize(), supervisor_retry=None)
                self.assertEqual(worker_failure_policy.pending_dispatch_failure(
                    state, task, alias, config=self.config), f"run-{n}")
                task["supervisor_retry"] = f"run-{n}"
                worker_failure_policy.acknowledge_dispatched_retry(state, task, alias, config=self.config)
                receipt = state["provider_guardrails"]["task_failure_streaks"][f"{task['id']}:{alias}"]
                self.assertNotIn("failure_id", receipt)
                self.assertEqual(receipt["count"], 1)
                self.assertEqual(receipt["last_failure_kind"], "interrupted")

    def test_cross_alias_failures_survive_explicit_reassignment(self) -> None:
        state: dict[str, Any] = {"provider_guardrails": {"task_failure_streaks": {}, "dispatch_pauses": {}}}
        task_id = "TASK-ALIAS-001"
        task = {
            "id": task_id,
            "status": "in_progress",
            "owner": "Antigravity",
            "reviewer": "Codex2",
        }
        status_data = {"tasks": [task]}
        self.status_file.write_text(json.dumps(status_data), encoding="utf-8")

        # 1. Antigravity fails
        w1 = {"task_id": task_id, "provider": "antigravity", "logical_agent_id": "antigravity", "run_id": "run-1"}
        worker_failure_policy.record_task_failure_streak(state, w1, "terminating 1 background task(s) on exit", failure_kind="interrupted")
        worker_failure_policy.record_task_failure_streak(state, w1, "terminating 1 background task(s) on exit", failure_kind="interrupted")
        self.assertEqual(state["provider_guardrails"]["task_failure_streaks"][f"{task_id}:antigravity"]["count"], 2)

        with (
            mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
            mock.patch("status_transition.sync_status_pipeline", return_value=True),
        ):
            self.assertTrue(worker_failure_policy.persist_task_reassignment(
                self.config, task_id=task_id, new_owner="Antigravity2", new_reviewer="Codex2",
                message="Supervisor selected another alias"))
            # Streak for antigravity is preserved (not cleared)
            self.assertIn(f"{task_id}:antigravity", state["provider_guardrails"]["task_failure_streaks"])

            # 2. Antigravity2 fails on same unprogressed task
            task = worker_failure_policy.canonical_task_record(self.config, task_id)
            self.assertEqual(task["owner"], "Antigravity2")
            self.assertIsNone(worker_failure_policy.pending_dispatch_failure(state, task, "antigravity2"))
            w2 = {"task_id": task_id, "provider": "antigravity", "logical_agent_id": "antigravity2", "run_id": "run-2"}
            worker_failure_policy.record_task_failure_streak(state, w2, "terminating 1 background task(s) on exit", failure_kind="interrupted")
            worker_failure_policy.record_task_failure_streak(state, w2, "terminating 1 background task(s) on exit", failure_kind="interrupted")
            self.assertEqual(state["provider_guardrails"]["task_failure_streaks"][f"{task_id}:antigravity2"]["count"], 2)

            self.assertEqual(worker_failure_policy.pending_dispatch_failure(state, task, "antigravity2"), "run-2")
            task["supervisor_retry"] = "run-1"
            self.assertEqual(worker_failure_policy.pending_dispatch_failure(state, task, "antigravity2"), "run-2")
            self.assertEqual(worker_failure_policy.canonical_task_record(self.config, task_id)["owner"], "Antigravity2")

    def _synthetic_worktree(self) -> Path:
        """A real, empty Git checkout under this test's tmpdir.

        Its index, HEAD and untracked listing are genuine metadata that hold no
        protected body domain entry, so the shared guard is satisfied by proof,
        not by a mock; HEAD, dirt and operation state stay mocked per case.
        """
        path = Path(self.tmpdir.name) / "test-worktree"
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
        return path

    def test_same_dirty_fingerprint_redispatch_and_handoff_bounds(self) -> None:
        """Verify unsealed handoff recording, same dirty fingerprint redispatch, and rejection boundaries."""
        state: dict[str, Any] = {"worker_worktrees": {"handoff_blocks": {}}}
        fake_path = self._synthetic_worktree()
        worker = {
            "run_id": "run-dirty-001",
            "task_id": "TASK-DIRTY-001",
            "workspace_path": str(fake_path),
            "workspace_branch": "task/TASK-DIRTY-001",
        }
        task = {"id": "TASK-DIRTY-001", "owner": "Antigravity7", "status": "in_progress"}
        seal = worker_workspace.WorkerHandoffSeal(
            accepted=False,
            reason="owner_dirty",
            detail="1 dirty change: modified_file.py",
            head_sha="a" * 40,
            dirt_fingerprint="fingerprint-xyz-123",
        )
        worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, seal)
        self.assertIn("TASK-DIRTY-001", state["worker_worktrees"]["handoff_blocks"])
        block = state["worker_worktrees"]["handoff_blocks"]["TASK-DIRTY-001"]
        self.assertEqual(block["dirt_fingerprint"], "fingerprint-xyz-123")
        self.assertEqual(block["head_sha"], "a" * 40)
        self.assertEqual(block["owner"], "Antigravity7")

        req_same_owner = DeliveryRequest(
            task_id="TASK-DIRTY-001",
            agent_id="Antigravity7",
            provider="antigravity",
            delivery_mode="antigravity",
            message="wake",
            reason="owned_in_progress_dispatch",
        )
        mock_insp = mock.Mock(kind="owner_dirty", fingerprint="fingerprint-xyz-123")
        with (
            mock.patch.object(worktree_cleanliness, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(worker_workspace, "_git_operation_in_progress", return_value=False),
            mock.patch.object(supervisor, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(supervisor, "_git_operation_in_progress", return_value=False),
        ):
            # 1. Same owner, matching dirty fingerprint & HEAD -> allowed
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config,
                state,
                req_same_owner,
                task,
                target_agent="Antigravity7",
                worktree_path=fake_path,
                branch="task/TASK-DIRTY-001",
            )
            self.assertTrue(allowed, f"Expected allowed, got detail: {detail}")
            self.assertEqual(detail, "1 dirty change: modified_file.py")

            # 2. Different target agent (alias or another agent) -> rejected
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config,
                state,
                req_same_owner,
                task,
                target_agent="Codex2",
                worktree_path=fake_path,
                branch="task/TASK-DIRTY-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(detail, "not_same_owner")

        # 3. Changed dirt fingerprint -> rejected
        mock_diff_insp = mock.Mock(kind="owner_dirty", fingerprint="different-fingerprint")
        with (
            mock.patch.object(worktree_cleanliness, "inspect_worktree", return_value=mock_diff_insp),
            mock.patch.object(worker_workspace, "inspect_worktree", return_value=mock_diff_insp),
            mock.patch.object(worker_workspace, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(worker_workspace, "_git_operation_in_progress", return_value=False),
            mock.patch.object(supervisor, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(supervisor, "_git_operation_in_progress", return_value=False),
        ):
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config,
                state,
                req_same_owner,
                task,
                target_agent="Antigravity7",
                worktree_path=fake_path,
                branch="task/TASK-DIRTY-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(detail, "dirt_changed")

        # 4. Same owner, same HEAD and dirt, but untracked protected body domain
        #    content (synthetic namespace) in the checkout -> refused by metadata
        domain = fake_path / "archive" / "guarded" / "zone" / ".gitignore"
        domain.parent.mkdir(parents=True)
        domain.write_text("synthetic\n", encoding="utf-8")
        with (
            mock.patch.object(worktree_cleanliness, "PROTECTED_BODY_PREFIXES", ("guarded/zone",)),
            mock.patch.object(worktree_cleanliness, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(worker_workspace, "_git_operation_in_progress", return_value=False),
            mock.patch.object(supervisor, "_git_commit_oid", return_value="a" * 40),
            mock.patch.object(supervisor, "_git_operation_in_progress", return_value=False),
        ):
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config,
                state,
                req_same_owner,
                task,
                target_agent="Antigravity7",
                worktree_path=fake_path,
                branch="task/TASK-DIRTY-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(detail, "protected_metadata_refused")

    def test_repeated_handoffs_count_rejections_and_require_the_same_seal(self) -> None:
        state: dict[str, Any] = {"worker_worktrees": {"handoff_blocks": {}}}
        fake_path = self._synthetic_worktree()
        worker = {
            "run_id": "run-dirty-001",
            "task_id": "TASK-DIRTY-BOUND-001",
            "workspace_path": str(fake_path),
            "workspace_branch": "task/TASK-DIRTY-BOUND-001",
        }
        task = {"id": "TASK-DIRTY-BOUND-001", "owner": "Antigravity7", "status": "in_progress"}
        seal = worker_workspace.WorkerHandoffSeal(
            accepted=False,
            reason="owner_dirty",
            detail="1 dirty change: modified_file.py",
            head_sha="b" * 40,
            dirt_fingerprint="fingerprint-abc-456",
        )

        # 1st rejection
        worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, seal)
        self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-DIRTY-BOUND-001"]["rejection_count"], 1)

        req = DeliveryRequest(
            task_id="TASK-DIRTY-BOUND-001",
            agent_id="Antigravity7",
            provider="antigravity",
            delivery_mode="antigravity",
            message="wake",
            reason="owned_in_progress_dispatch",
        )
        mock_insp = mock.Mock(kind="owner_dirty", fingerprint="fingerprint-abc-456")
        with (
            mock.patch.object(worktree_cleanliness, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "inspect_worktree", return_value=mock_insp),
            mock.patch.object(worker_workspace, "_git_commit_oid", return_value="b" * 40),
            mock.patch.object(worker_workspace, "_git_operation_in_progress", return_value=False),
            mock.patch.object(supervisor, "_git_commit_oid", return_value="b" * 40),
            mock.patch.object(supervisor, "_git_operation_in_progress", return_value=False),
        ):
            # Continuation allowed on 1st rejection
            allowed, _ = worker_workspace.sealed_owner_continuation_allowed(
                self.config, state, req, task, target_agent="Antigravity7", worktree_path=fake_path, branch="task/TASK-DIRTY-BOUND-001"
            )
            self.assertTrue(allowed)

            # 2nd rejection (same dirt fingerprint & head)
            worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, seal)
            self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-DIRTY-BOUND-001"]["rejection_count"], 2)
            allowed, _ = worker_workspace.sealed_owner_continuation_allowed(
                self.config, state, req, task, target_agent="Antigravity7", worktree_path=fake_path, branch="task/TASK-DIRTY-BOUND-001"
            )
            self.assertTrue(allowed)

            # Counts inform the Supervisor. Lease eligibility still requires the exact seal.
            worker_workspace.record_unsealed_worker_handoff(self.config, state, worker, task, seal)
            self.assertEqual(state["worker_worktrees"]["handoff_blocks"]["TASK-DIRTY-BOUND-001"]["rejection_count"], 3)
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config, state, req, task, target_agent="Antigravity7", worktree_path=fake_path, branch="task/TASK-DIRTY-BOUND-001"
            )
            self.assertTrue(allowed, detail)
            mock_insp.fingerprint = "changed-after-third-rejection"
            allowed, detail = worker_workspace.sealed_owner_continuation_allowed(
                self.config, state, req, task, target_agent="Antigravity7",
                worktree_path=fake_path, branch="task/TASK-DIRTY-BOUND-001",
            )
            self.assertFalse(allowed)
            self.assertEqual(detail, "dirt_changed")


if __name__ == "__main__":
    unittest.main()


class ProtectedClaudeResumeTests(unittest.TestCase):
    """Resume is the same native launch: same canonical guard, same sandbox."""

    def _resume(self, canonical, prepared):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            task = {"id": "GUARD-RES-1"}
            if canonical is not None:
                task["protected_paths"] = canonical
            (root / "ai-status.json").write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
            config = {
                "paths": {
                    "state_file": str(root / "state.json"),
                    "status_file": str(root / "ai-status.json"),
                    "activity_log": str(root / "activity.jsonl"),
                },
                "providers": {"claude": {"runtime": {"cli": "claude"}}},
            }
            metadata = {"workspace_path": str(root), "status_root": str(root)}
            if prepared is not None:
                metadata["protected_paths"] = prepared
            worker = {
                "run_id": "run-1",
                "session_id": "sess-1",
                "agent_id": "claude",
                "task_id": "GUARD-RES-1",
                "request_snapshot": {"metadata": metadata},
            }
            with (
                mock.patch.object(worker_failure_policy, "configured_provider_binary", return_value="claude"),
                mock.patch.object(
                    worker_failure_policy, "spawn_background_process", return_value=(mock.Mock(pid=77), None)
                ) as spawn,
                mock.patch.object(supervisor, "write_activity_log") as activity,
            ):
                result = worker_failure_policy.resume_claude_worker(config, worker, {})
        return result, worker, spawn, activity, root

    def test_resume_reuses_the_prepared_protection(self) -> None:
        result, _worker, spawn, _activity, root = self._resume(["guarded/zone"], ["guarded/zone"])
        self.assertIsNotNone(result)
        self.assertEqual(spawn.call_args.kwargs["protected_paths"], ("guarded/zone",))
        self.assertEqual(spawn.call_args.kwargs["protected_alias_roots"], (root.resolve(),))

    def test_resume_refuses_policy_loss_or_drift_without_spawning(self) -> None:
        for canonical, prepared in ((None, ["guarded/zone"]), (["guarded/zone"], None), (["guarded"], ["guarded/zone"])):
            with self.subTest(canonical=canonical, prepared=prepared):
                result, worker, spawn, activity, _root = self._resume(canonical, prepared)
                self.assertIsNone(result)
                spawn.assert_not_called()
                self.assertIn("protected_resume_refused", worker)
                self.assertNotIn("pid", worker)
                self.assertEqual(
                    activity.call_args.args[1]["type"], "worker_resume_protected_execution_refused"
                )


class TerminalLocalHandoffPollTests(unittest.TestCase):
    """The real poll chain over owned Git fixtures: commits stay local, origin stays put."""

    TASK_ID = "T-LOCAL-001"
    BRANCH = f"task/{TASK_ID}"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "gitconfig").touch()
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git_run(self.repo, "init", "--quiet", "-b", "dev")
        _git_run(self.repo, "config", "user.email", "test@pantheon.local")
        _git_run(self.repo, "config", "user.name", "Test Runner")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        _git_run(self.repo, "add", "README.md")
        _git_run(self.repo, "commit", "--quiet", "-m", "base")
        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        _git_run(self.origin, "init", "--bare", "--quiet")
        _git_run(self.repo, "remote", "add", "origin", str(self.origin))
        _git_run(self.repo, "push", "--quiet", "-u", "origin", "dev")
        self.base = _git_run(self.repo, "rev-parse", "HEAD")
        _git_run(self.repo, "branch", self.BRANCH, "dev")
        _git_run(self.repo, "push", "--quiet", "origin", self.BRANCH)

        self.status_file = self.root / "ai-status.json"
        self.task: dict[str, Any] = {
            "id": self.TASK_ID,
            "title": "Local anchor",
            "owner": "Claude",
            "reviewer": "Codex",
            "status": "in_progress",
            "repository": "pantheon",
            "branch": self.BRANCH,
            "next": "Working",
        }
        self.blocker = {"task_id": self.TASK_ID, "owner": "Claude", "waiting_for": "Codex", "status": "open"}
        self.other_tasks: list[dict[str, Any]] = []
        self._write_board()
        (self.root / "approval_queue.json").write_text('{"pending": [], "history": []}', encoding="utf-8")
        (self.root / "event_queue.jsonl").touch()
        self.config: dict[str, Any] = {
            "paths": {
                "status_file": str(self.status_file),
                "state_file": str(self.root / "runtime-state.json"),
                "activity_log": str(self.root / "activity.jsonl"),
                "event_queue": str(self.root / "event_queue.jsonl"),
                "approval_queue": str(self.root / "approval_queue.json"),
                "approval_history": str(self.root / "approval_history.json"),
            },
            "schema": {"assignee_field": "owner"},
            "coordination": {
                "repositories": {"pantheon": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"}}
            },
            "branch_workflow": {"task_branch_prefix": "task/", "dev_branch": "dev"},
            "worker_worktrees": {"root": str(self.root / "worktrees")},
            "worker_reassignment": {"enabled": False},
            "providers": {
                "claude": {"dispatch_group": "claude", "delivery_mode": "claude_cli"},
                "codex": {"dispatch_group": "codex", "delivery_mode": "codex"},
            },
            "agents": {
                "claude": {"display_name": "Claude", "provider": "claude", "adapter": "claude_cli", "account_pool": "claude_main"},
                "codex": {"display_name": "Codex", "provider": "codex", "adapter": "codex", "account_pool": "codex_main"},
            },
            "account_pools": {
                "claude_main": {"enabled": True, "max_concurrent": 2, "providers": ["claude"]},
                "codex_main": {"enabled": True, "max_concurrent": 2, "providers": ["codex"]},
            },
        }
        # Origin is read for real, by the original resolver, from the synthetic
        # bare remote; only its repository lookup is bound to this fixture.
        supervisor.runtime_ai_status._TASK_SHA_CACHE.clear()
        self.addCleanup(supervisor.runtime_ai_status._TASK_SHA_CACHE.clear)
        for patcher in (
            mock.patch.object(supervisor.runtime_ai_status, "ROOT", self.repo),
            mock.patch.object(supervisor.runtime_ai_status, "loaded_task_record", return_value=None),
            mock.patch.object(supervisor, "materialize_worker_context_files", return_value=[]),
            mock.patch.object(supervisor, "console_log"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_board(self) -> None:
        self.status_file.write_text(
            json.dumps({"tasks": [self.task, *self.other_tasks], "blockers": [self.blocker], "handoffs": []}, indent=2),
            encoding="utf-8",
        )

    def _set_task(self, **fields: Any) -> None:
        self.task.update(fields)
        self._write_board()

    def _commit(self, name: str = "anchor.txt", text: str = "real work\n") -> str:
        (self.worktree / name).write_text(text, encoding="utf-8")
        _git_run(self.worktree, "add", name)
        _git_run(self.worktree, "commit", "--quiet", "-m", f"anchor {name}")
        return _git_run(self.worktree, "rev-parse", "HEAD")

    def _dispatch(self, *, status: str = "running", runner: dict[str, Any] | None = None) -> dict[str, Any]:
        """Prepare through the original owner, then snapshot it as the worker record."""
        request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="go",
            task_id=self.TASK_ID,
            reason="owned_ready_dispatch",
            metadata={
                "task": {
                    "id": self.TASK_ID,
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "in_progress",
                    "head": self.base,
                    "pr_url": None,
                    "artifacts": [],
                }
            },
        )
        self.state: dict[str, Any] = {
            "workers": {},
            "queue": {"events": {"evt-1": {"status": "started"}}},
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
        }
        ok, message = supervisor.prepare_worker_workspace(
            self.config, self.state, request, queue_event_id="evt-1", target_agent="Claude", base_cache={}
        )
        self.assertTrue(ok, message)
        self.worktree = Path(request.metadata["workspace_path"])
        marker = self.root / "runner-status.json"
        marker.write_text(json.dumps(runner or {"status": "completed", "exit_code": 0, "signal": None}), encoding="utf-8")
        # The shape process_queue records after a real delivery.
        self.state["queue"]["events"]["evt-1"].update(
            {
                "status": "started",
                "attempt_count": 1,
                "last_attempt_at": "2026-11-05T00:00:00Z",
                "run_id": "run-1",
                "lease_owner": "run-1",
                "processed_at": "2026-11-05T00:00:00Z",
            }
        )
        self.worker = {
            "run_id": "run-1",
            "task_id": self.TASK_ID,
            "provider": "claude",
            "agent_id": "claude",
            "logical_agent_id": "claude",
            "target_agent": "Claude",
            "status": status,
            "pid": 999999,
            "queue_event_id": "evt-1",
            "retry_count": 0,
            "attempt_count": 1,
            "reason": "owned_ready_dispatch",
            "runner_status_path": str(marker),
            "workspace_mode": request.metadata["workspace_mode"],
            "workspace_path": request.metadata["workspace_path"],
            "workspace_branch": request.metadata["workspace_branch"],
            "repository_id": request.metadata["repository_id"],
            "request_snapshot": supervisor.request_snapshot(request),
        }
        self.state["workers"]["run-1"] = self.worker
        return self.worker

    def _poll(self, *, higher_priority: bool = False) -> dict[str, Any]:
        with mock.patch.object(supervisor, "higher_priority_ready_task_exists", return_value=higher_priority):
            supervisor.poll_workers(self.config, self.state, provider_report={})
        return self.state["workers"].get("run-1", {})

    def _assert_settled_as_progress(self, board_before: bytes) -> None:
        self.assertEqual(self.worker["status"], "completed", self.worker.get("last_error"))
        self.assertEqual(self.worker["progress_outcome"], "incremental_progress")
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")
        self.assertEqual(self.status_file.read_bytes(), board_before, "the canonical record must stay untouched")
        self.assertEqual(_git_run(self.origin, "rev-parse", self.BRANCH), self.base, "nothing may be published")

    def _assert_not_credited(self) -> None:
        self.assertNotEqual(self.worker.get("progress_outcome"), "incremental_progress")
        self.assertEqual(_git_run(self.origin, "rev-parse", self.BRANCH), self.base)

    def _proof(self) -> worker_workspace.TerminalLocalHandoff:
        task = json.loads(self.status_file.read_text(encoding="utf-8"))["tasks"][0]
        return worker_workspace.terminal_local_handoff(self.config, self.state, self.worker, task)

    def _blocked_after_real_commit(self) -> None:
        self._dispatch()
        self._commit()
        self._set_task(status="blocked", waiting_for="Codex", next="Root integration decision pending on the draft.")

    # --- genuine same-owner handoff -------------------------------------

    def test_blocked_owner_with_real_local_commit_settles_through_original_flow(self) -> None:
        self._blocked_after_real_commit()
        board = self.status_file.read_bytes()
        task_map = supervisor.task_index_from_status(self.config, supervisor.load_status(self.config))
        self.assertFalse(supervisor.worker_matches_current_assignment(self.config, self.worker, task_map))
        self._poll()
        self._assert_settled_as_progress(board)

    def test_in_progress_owner_real_anchor_is_progress_not_no_progress(self) -> None:
        self._dispatch()
        self._commit()
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_settled_as_progress(board)

    def test_higher_priority_work_does_not_preempt_a_finished_handoff(self) -> None:
        self._blocked_after_real_commit()
        board = self.status_file.read_bytes()
        self._poll(higher_priority=True)
        self._assert_settled_as_progress(board)
        self.assertIsNone(self.worker.get("last_error"))

    def test_dead_stalled_owner_shares_the_same_proof(self) -> None:
        self._dispatch(status="stalled")
        self._commit()
        self._set_task(status="blocked", waiting_for="Codex")
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_settled_as_progress(board)

    def test_rebased_continuation_is_not_rejected_for_changed_ancestry(self) -> None:
        self._dispatch()
        self._commit("first.txt", "one\n")
        self._dispatch()  # launch baseline is the old anchor
        (self.worktree / "first.txt").write_text("rewritten\n", encoding="utf-8")
        _git_run(self.worktree, "add", "first.txt")
        _git_run(self.worktree, "commit", "--amend", "--quiet", "-m", "rewritten anchor")
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_settled_as_progress(board)

    # --- no new work ----------------------------------------------------

    def test_reused_old_anchor_with_zero_new_commits_stays_no_progress(self) -> None:
        self._dispatch()
        anchor = self._commit()
        worker = self._dispatch()
        self.assertEqual(worker["request_snapshot"]["metadata"]["workspace_launch_head"], anchor)
        self.assertNotEqual(anchor, self.base)
        self.assertEqual(self._proof().reason, "no_new_commit")
        self._poll()
        self._assert_not_credited()
        self.assertEqual(self.worker["status"], "failed")
        self.assertEqual(self.worker["last_error"], supervisor.NO_PROGRESS_WORKER_EXIT_REASON)

    def test_reused_old_anchor_blocked_is_not_attributed_to_this_run(self) -> None:
        self._dispatch()
        self._commit()
        self._dispatch()
        self._set_task(status="blocked", waiting_for="Codex")
        self._poll()
        self._assert_not_credited()
        self.assertEqual(self.worker["status"], "superseded")

    def test_missing_launch_baseline_is_unproven_and_not_backfilled(self) -> None:
        self._blocked_after_real_commit()
        del self.worker["request_snapshot"]["metadata"]["workspace_launch_head"]
        self.assertEqual(self._proof().reason, "launch_head_unproven")
        self._poll()
        self._assert_not_credited()
        self.assertNotIn("workspace_launch_head", self.worker["request_snapshot"]["metadata"])

    def test_rewind_and_empty_commit_are_not_new_work(self) -> None:
        self._dispatch()
        self._commit()
        self._dispatch()
        _git_run(self.worktree, "commit", "--allow-empty", "--quiet", "-m", "empty")
        self.assertEqual(self._proof().reason, "no_tree_change")
        _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)
        self.assertEqual(self._proof().reason, "no_new_commit")

    def test_ready_claim_without_submission_stays_no_progress(self) -> None:
        self._dispatch()
        self._commit()
        self._set_task(next="ready for review")
        self.assertEqual(self._proof().reason, "ready_without_submission")
        self._poll()
        self._assert_not_credited()
        self.assertEqual(self.worker["status"], "failed")

    # --- identity and custody -------------------------------------------

    def test_identity_drift_refuses_and_keeps_original_supersede(self) -> None:
        for field, value, reason in (
            ("owner", "Codex", "not_owner_execution"),
            ("reviewer", "Claude", "reviewer_moved_since_dispatch"),
            ("helper_execution_lease", {"claimed_by": "Codex"}, "helper_claim_present"),
        ):
            with self.subTest(field=field):
                self._blocked_after_real_commit()
                self._set_task(**{field: value})
                self.assertEqual(self._proof().reason, reason)
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.worker["status"], "superseded")
                self.task.update({"owner": "Claude", "reviewer": "Codex", "status": "in_progress"})
                self.task.pop("helper_execution_lease", None)
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_stale_poll_snapshot_cannot_vouch_for_a_moved_owner(self) -> None:
        self._blocked_after_real_commit()
        stale = dict(self.task)
        self._set_task(owner="Codex", reviewer="Claude")
        proof = worker_workspace.terminal_local_handoff(self.config, self.state, self.worker, stale)
        self.assertFalse(proof.verified)

    def test_physical_slot_and_role_mismatch_refuse(self) -> None:
        self._blocked_after_real_commit()
        self.worker["agent_id"] = "codex"
        self.assertEqual(self._proof().reason, "physical_slot_mismatch")
        self.worker["agent_id"] = "claude"
        self.worker["request_snapshot"]["reason"] = "review_ready_dispatch"
        self.assertEqual(self._proof().reason, "not_owner_execution")
        self.worker["request_snapshot"]["reason"] = "helper_claim_dispatch"
        self.assertEqual(self._proof().reason, "not_owner_execution")

    def test_seal_and_checkout_failures_refuse(self) -> None:
        cases = {
            "dirty": lambda: (self.worktree / "wip.txt").write_text("uncommitted\n", encoding="utf-8"),
            "wrong_branch": lambda: _git_run(self.worktree, "checkout", "--quiet", "-b", "someone-else"),
            "git_operation": lambda: Path(_git_run(self.worktree, "rev-parse", "--absolute-git-dir"), "MERGE_HEAD").write_text(self.base + "\n"),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                self._dispatch()
                head = _git_run(self.worktree, "rev-parse", "HEAD")
                self._commit(f"{name}.txt")
                self._set_task(status="blocked", waiting_for="Codex")
                damage()
                self.assertFalse(self._proof().verified)
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.worker["status"], "superseded")
                # Restore the checkout for the next subcase.
                if name == "wrong_branch":
                    _git_run(self.worktree, "checkout", "--quiet", self.BRANCH)
                (self.worktree / "wip.txt").unlink(missing_ok=True)
                Path(_git_run(self.worktree, "rev-parse", "--absolute-git-dir"), "MERGE_HEAD").unlink(missing_ok=True)
                _git_run(self.worktree, "reset", "--quiet", "--hard", head)
                self._set_task(status="in_progress")

    def test_foreign_or_unregistered_checkout_is_not_trusted(self) -> None:
        self._blocked_after_real_commit()
        foreign = self.root / "foreign"
        foreign.mkdir()
        _git_run(foreign, "init", "--quiet", "-b", self.BRANCH)
        _git_run(foreign, "config", "user.email", "x@example.invalid")
        _git_run(foreign, "config", "user.name", "x")
        _git_run(foreign, "commit", "--allow-empty", "--quiet", "-m", "foreign")
        self.worker["workspace_path"] = str(foreign)
        self.assertEqual(self._proof().reason, "checkout_unverified")
        self.assertEqual(self.worker["worktree_activity"]["reason"], "untrusted_repository")

    def test_protection_drift_after_prepare_refuses(self) -> None:
        self._blocked_after_real_commit()
        self._set_task(protected_paths=["guarded/zone"])
        self.assertEqual(self._proof().reason, "protected_policy_drift")

    def test_failed_signalled_or_terminated_runner_is_not_success(self) -> None:
        for runner in (
            {"status": "failed", "exit_code": 1, "signal": None},
            {"status": "failed", "exit_code": -15, "signal": "SIGTERM"},
        ):
            with self.subTest(runner=runner):
                self._dispatch(runner=runner)
                self._commit(f"r{runner['exit_code']}.txt")
                self._set_task(status="blocked", waiting_for="Codex")
                supervisor.update_worker_runtime_markers(self.worker)
                self.assertEqual(self._proof().reason, "runner_not_successful")
                self._poll()
                self._assert_not_credited()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)
                self._set_task(status="in_progress")

    def test_surviving_writer_and_pending_fence_refuse(self) -> None:
        self._blocked_after_real_commit()
        self.worker["child_pid"] = os.getpid()
        self.assertEqual(self._proof().reason, "writer_alive")
        self.worker.pop("child_pid")
        self.worker["pending_fence"] = {"pool_id": "claude_main", "reason": "quota"}
        self.assertEqual(self._proof().reason, "pending_fence")
        with mock.patch.object(supervisor, "worker_writers_are_alive", return_value=True):
            self._poll()
        self.assertEqual(self.worker["status"], "running", "the original fence keeps precedence")
        self._assert_not_credited()

    def test_parked_retry_approval_and_handed_off_statuses_keep_their_owners(self) -> None:
        for status in ("retry_backoff", "waiting_approval", "suspended_approval", "fallback", "manual_pending"):
            with self.subTest(status=status):
                self._dispatch(status=status)
                self._commit(f"{status}.txt")
                self.task.update(status="blocked", waiting_for="Codex")
                self._write_board()
                self.assertEqual(self._proof().reason, "worker_status_not_eligible")
                self._poll()
                self._assert_not_credited()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)
                self._set_task(status="in_progress")

    def test_pending_approval_keeps_precedence(self) -> None:
        self._dispatch()
        self._commit()
        self._set_task(status="blocked", waiting_for="Human/Ops")
        (self.root / "approval_queue.json").write_text(
            json.dumps({"pending": [{"approval_id": "a-1", "worker_run_id": "run-1", "status": "pending"}], "history": []}),
            encoding="utf-8",
        )
        self._poll()
        self._assert_not_credited()
        self.assertNotEqual(self.worker.get("status"), "completed")

    def test_second_writer_on_the_same_task_refuses(self) -> None:
        self._blocked_after_real_commit()
        self.state["workers"]["run-2"] = {"run_id": "run-2", "task_id": self.TASK_ID, "pid": os.getpid()}
        self.assertEqual(self._proof().reason, "another_writer_alive")

    def _requeue(self) -> dict[str, Any]:
        record = self.state["queue"]["events"]["evt-1"]
        supervisor._reset_queue_record_for_redispatch(record, reason="redispatch")
        self.assertEqual(record["status"], "queued")
        self.assertNotIn("lease_owner", record)
        return record

    def test_requeued_event_is_neither_credited_nor_consumed_by_the_old_run(self) -> None:
        for task_status in ("blocked", "in_progress"):
            with self.subTest(task_status=task_status):
                self._dispatch()
                self._commit(f"{task_status}.txt")
                self._set_task(status=task_status, waiting_for="Codex")
                record = self._requeue()
                before = dict(record)
                self.assertEqual(self._proof().reason, "queue_event_not_bound_to_run")
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
                self.assertIn(self.worker["status"], {"superseded", "failed"})
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)
                self._set_task(status="in_progress")

    def test_requeued_event_survives_the_assignment_mismatch_fallback_and_preemption(self) -> None:
        for higher_priority, alive, expected in (
            (False, False, "superseded"),
            (True, True, "superseded"),
            (True, False, "failed"),
        ):
            with self.subTest(higher_priority=higher_priority, alive=alive):
                self._dispatch()
                self._commit()
                if higher_priority:
                    self._set_task(status="in_progress")
                else:
                    self._set_task(status="blocked", owner="Codex", reviewer="Claude")
                record = self._requeue()
                before = dict(record)
                with (
                    mock.patch.object(supervisor, "pid_is_alive", return_value=alive),
                    mock.patch.object(supervisor, "terminate_worker_pid") as terminate,
                ):
                    self._poll(higher_priority=higher_priority)
                if alive:
                    terminate.assert_called_once_with(self.worker["pid"])
                else:
                    terminate.assert_not_called()
                self.assertEqual(self.worker["status"], expected)
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
                self.task.update(owner="Claude", reviewer="Codex", status="in_progress")
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_event_moved_to_another_run_is_not_credited_or_rewritten(self) -> None:
        for fields in ({"run_id": "run-9", "lease_owner": "run-9"}, {"lease_owner": "run-9"}, {"run_id": "run-9"}):
            with self.subTest(fields=fields):
                self._blocked_after_real_commit()
                record = self.state["queue"]["events"]["evt-1"]
                record.update(fields)
                before = dict(record)
                self.assertEqual(self._proof().reason, "queue_event_not_bound_to_run")
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
                self.task.update(status="in_progress")
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_unbound_or_unlaunched_event_shapes_are_not_credited(self) -> None:
        for name, mutate in (
            ("no run binding", lambda r: (r.pop("run_id"), r.pop("lease_owner"))),
            ("no lease", lambda r: r.pop("lease_owner")),
            ("no run", lambda r: r.pop("run_id")),
            ("manual pending", lambda r: r.update(status="manual_pending")),
            ("already completed", lambda r: r.update(status="completed")),
        ):
            with self.subTest(name):
                self._blocked_after_real_commit()
                mutate(self.state["queue"]["events"]["evt-1"])
                self.assertEqual(self._proof().reason, "queue_event_not_bound_to_run")
                self.state["queue"]["events"].pop("evt-1")
                self.assertEqual(self._proof().reason, "queue_event_not_bound_to_run")
                self.task.update(status="in_progress")
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_retry_child_still_settles_the_event_its_parent_held(self) -> None:
        self._dispatch()
        self.worker["run_id"] = "run-child"
        self.worker["parent_run_id"] = "run-1"
        self.state["workers"] = {"run-child": self.worker}
        self.assertFalse(runtime_state.queue_event_moved_from_worker(self.state, self.worker))
        supervisor.poll_workers(self.config, self.state, provider_report={})
        self.assertIn(self.state["queue"]["events"]["evt-1"]["status"], {"completed", "failed"})

    def test_live_heartbeat_does_not_take_a_requeued_event_back(self) -> None:
        self._dispatch()
        self.worker["last_heartbeat_at"] = supervisor.utc_now()
        record = self._requeue()
        before = dict(record)
        with (
            mock.patch.object(supervisor, "pid_is_alive", return_value=True),
            mock.patch.object(supervisor, "refresh_worker_lease") as refresh,
        ):
            self._poll()
        refresh.assert_called_once()
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def test_approval_wait_does_not_overwrite_a_requeued_event(self) -> None:
        self._dispatch()
        record = self._requeue()
        before = dict(record)
        (self.root / "approval_queue.json").write_text(
            json.dumps({"pending": [{"approval_id": "a-1", "worker_run_id": "run-1", "status": "pending"}], "history": []}),
            encoding="utf-8",
        )
        with mock.patch.object(supervisor, "worker_supports_approval_resume", return_value=True):
            self._poll()
        self.assertEqual(self.worker["status"], "suspended_approval")
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def test_fence_settlement_leaves_a_requeued_event_alone(self) -> None:
        self._dispatch()
        record = self._requeue()
        before = dict(record)
        with mock.patch.object(supervisor, "pid_is_alive", return_value=False):
            settled = worker_failure_policy._settle_fenced_sibling_worker(
                self.config, self.state, self.worker, "claude_main", "Individual quota reached"
            )
        self.assertTrue(settled)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    # --- retry and fallback launch: the real poll, spied only at adapter.deliver

    FAILED_RUNNER = {"status": "failed", "exit_code": 1, "signal": None}
    # Each way an event stops being this run's: the original reset and each field
    # naming another run.
    MOVED_EVENTS = (
        ("reset", lambda record: supervisor._reset_queue_record_for_redispatch(record, reason="redispatch")),
        ("foreign run", lambda record: record.update(run_id="run-9", lease_owner="run-9")),
        ("foreign lease", lambda record: record.update(lease_owner="run-9")),
        ("foreign record", lambda record: record.update(run_id="run-9")),
    )

    def _launch_spy(self) -> Any:
        """Replace only the adapter's deliver; every launch below it would be a real process."""
        from adapters.base import DeliveryResult

        # Launch persistence keeps only queue records whose event is really queued.
        runtime_state.enqueue_event(
            self.config,
            {
                "event_id": "evt-1",
                "target_agent": "claude",
                "provider": "claude",
                "task_id": self.TASK_ID,
                "reason": "owned_in_progress_dispatch",
                "message": "go",
            },
        )
        sleeper = subprocess.Popen(["sleep", "300"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        launches: list[tuple[str, Any]] = []

        def build(mode: str, **_: Any) -> Any:
            def deliver(request: Any) -> Any:
                launches.append((mode, request))
                manual = mode == "file_inbox"
                return DeliveryResult(
                    ok=True,
                    adapter=mode,
                    mode=mode,
                    target="fixture",
                    auto_delivered=not manual,
                    manual_confirmation_required=manual,
                    run_id=f"launched-{len(launches)}",
                    pid=sleeper.pid,
                )

            return mock.Mock(deliver=deliver)

        patcher = mock.patch.object(supervisor, "build_adapter", side_effect=build)
        patcher.start()
        self.addCleanup(patcher.stop)
        return launches

    def _park_for_retry(self, run_id: str = "run-1", *, due: bool = True) -> dict[str, Any]:
        worker = self.state["workers"][run_id]
        worker.update(
            status="retry_backoff",
            retry_count=int(worker.get("retry_count", 0)) + 1,
            next_retry_at="2000-01-01T00:00:00Z" if due else "2999-01-01T00:00:00Z",
            pid=999999,
        )
        return worker

    def _dispatch_failed(self, *, log_line: str = "Error when talking to gemini api: 429 rate limit") -> None:
        self.config["worker_retry"] = {"enabled": True, "max_attempts": 2, "jitter_seconds": 0}
        self._dispatch(runner=self.FAILED_RUNNER)
        log = self.root / "worker.log"
        log.write_text(log_line + "\n", encoding="utf-8")
        self.worker["log_path"] = str(log)

    def _enable_reassignment(self) -> Any:
        self.config["worker_reassignment"] = {
            "enabled": True,
            "eligible_statuses": ["in_progress"],
            "after_attempts": 1,
            "reassign_on_terminal_failure": True,
        }
        patches = (
            mock.patch.object(supervisor, "first_viable_agent", return_value="Gemini"),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=True),
        )
        persist = None
        for patcher in patches:
            persist = patcher.start()
            self.addCleanup(patcher.stop)
        return persist

    def _assert_stale_run_ended_without_side_effects(self, launches: list[Any], before: dict[str, Any], board: bytes) -> None:
        worker = self.state["workers"]["run-1"]
        self.assertEqual(launches, [])
        self.assertEqual(worker["status"], "superseded")
        self.assertIsNone(worker["next_retry_at"])
        self.assertEqual(self.status_file.read_bytes(), board)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
        # The caller's own next step in the real tick must not consume it either.
        supervisor.reconcile_queue_records(self.config, self.state)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def _process_queue_with_live_workers(self, live_pids: dict[str, list[int]]) -> None:
        """Run the real dispatch and its duplicate guard over this fixture's own process list."""
        with mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value=live_pids) as scan:
            supervisor.process_queue(self.config, self.state, self.REPORT)
        scan.assert_called_once_with()

    def _authorized_inbox_retry(self, live_pids: dict[str, list[int]] | None = None) -> None:
        # Reconstruct an inbox delivery with no process or runner result.
        worker = self.state["workers"]["run-1"]
        worker.update(status="manual_pending", mode="file_inbox", pid=None)
        worker.pop("runner_status_path", None)
        worker.pop("next_retry_at", None)
        record = self.state["queue"]["events"]["evt-1"]
        record.update(status="manual_pending", run_id="run-1", lease_owner="run-1")
        self._poll()
        self.assertEqual(worker["status"], "manual_pending")
        self._set_task(supervisor_retry="run-1")
        self._poll()
        self.assertNotIn("run-1", self.state["workers"])
        self._process_queue_with_live_workers(live_pids or {})

    def test_supervisor_requeues_only_one_attempt_on_the_same_event(self) -> None:
        launches = self._launch_spy()
        self._dispatch()
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1, self.state["queue"])
        child = self.state["workers"]["launched-1"]
        self.assertEqual(child["queue_event_id"], "evt-1")
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["lease_owner"], "launched-1")
        self._poll()
        self.assertEqual(len(launches), 1)

    def test_authorized_inbox_retry_waits_while_the_same_account_has_a_live_worker(self) -> None:
        launches = self._launch_spy()
        self._dispatch()
        self._authorized_inbox_retry({"Claude": [4242], "Codex": [4343]})
        self.assertEqual(launches, [])
        self.assertEqual(self.state["workers"], {})
        record = self.state["queue"]["events"]["evt-1"]
        self.assertEqual((record["status"], record["attempt_count"]), ("pending", 1))
        reason = "Claude already has live worker process(es) PID=4242; skipping dispatch to avoid duplicate workers"
        self.assertEqual(record["last_capacity_wait_reason"], reason)
        self.assertEqual(record["last_wait_reason"], f"Auto dispatch waiting for claude: {reason}")

        # Once that process is gone, another account's worker does not hold the same event back.
        self._process_queue_with_live_workers({"Codex": [4343]})
        self.assertEqual(len(launches), 1, self.state["queue"])
        child = self.state["workers"]["launched-1"]
        self.assertEqual((child["queue_event_id"], child["attempt_count"]), ("evt-1", 2))

    # --- a retry child: the event stays bound to its parent, the baseline is its own

    def _historical_child(self, parent_id="run-1"):
        """Prepare a real launch, then restore the link fields present in old journals.

        The current dispatcher must still settle these live children correctly.
        No native timer is allowed to generate another attempt.
        """
        parent = self.state["workers"][parent_id]
        request = DeliveryRequest(**json.loads(json.dumps(parent["request_snapshot"])))
        worker_workspace.record_workspace_launch_head(self.state, request)
        ok, run_id, _ = supervisor.start_worker_for_request(
            self.config, self.state, {}, request, queue_event_id=parent["queue_event_id"],
            attempt_count=parent["attempt_count"] + 1, event_id_for_log=parent["queue_event_id"],
        )
        self.assertTrue(ok, run_id)
        self.state["workers"][parent_id].update(status="retried", superseded_by_run_id=run_id)
        self.state["workers"][run_id].update(parent_run_id=parent_id, retry_count=parent["retry_count"])
        return run_id

    def _finished_retry_child(self) -> dict[str, Any]:
        """Complete a child already in progress during an upgrade."""
        run_id = self._historical_child()
        marker = self.root / "child-runner-status.json"
        marker.write_text(json.dumps({"status": "completed", "exit_code": 0, "signal": None}), encoding="utf-8")
        self.worker = self.state["workers"][run_id]
        self.worker.update(pid=999999, runner_status_path=str(marker))
        return self.worker

    def test_retry_child_with_its_own_commit_settles_on_its_parents_binding(self) -> None:
        for name, fields in (("blocked", {"status": "blocked", "waiting_for": "Codex"}), ("in progress", {})):
            with self.subTest(name):
                launches = self._launch_spy()
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                child = self._finished_retry_child()
                self.assertEqual(len(launches), 1)
                record = self.state["queue"]["events"]["evt-1"]
                self.assertEqual((record["run_id"], record["lease_owner"]), ("run-1", "run-1"))
                head = self._commit(f"child-{len(fields)}.txt")
                self._set_task(**fields)
                board = self.status_file.read_bytes()
                self.assertEqual(self._proof(), worker_workspace.TerminalLocalHandoff(True, "verified", head))
                self.assertEqual(child["request_snapshot"]["metadata"]["workspace_launch_head"], self.task_launch_head)
                self._poll()
                self._assert_settled_as_progress(board)
                self._set_task(status="in_progress")
                self.task.pop("waiting_for", None)
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    @property
    def task_launch_head(self) -> str:
        return self.state["workers"]["run-1"]["request_snapshot"]["metadata"]["workspace_launch_head"]

    def test_retry_child_is_not_credited_with_the_anchor_its_parent_left(self) -> None:
        for name, fields, expected_status in (
            ("blocked", {"status": "blocked", "waiting_for": "Codex"}, "superseded"),
            ("in progress", {}, "failed"),
        ):
            with self.subTest(name):
                launches = self._launch_spy()
                self._dispatch(runner=self.FAILED_RUNNER)
                launched_from = self.task_launch_head
                anchor = self._commit(f"parent-{len(fields)}.txt")
                self._park_for_retry()
                child = self._finished_retry_child()
                self.assertEqual(launches[0][1].metadata["workspace_launch_head"], anchor)
                self.assertEqual(child["request_snapshot"]["metadata"]["workspace_launch_head"], anchor)
                self.assertEqual(self.state["worker_worktrees"]["leases"][self.TASK_ID]["workspace_launch_head"], anchor)
                self.assertEqual(self.task_launch_head, launched_from, "the parent's own record stays what it was")
                self._set_task(**fields)
                board = self.status_file.read_bytes()
                self.assertEqual(self._proof().reason, "no_new_commit")
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.worker["status"], expected_status)
                self.assertEqual(self.status_file.read_bytes(), board)
                self._set_task(status="in_progress")
                self.task.pop("waiting_for", None)
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_each_retry_generation_starts_from_its_own_checkout_head(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._historical_child()
        first = self._commit("generation-1.txt")
        self._park_for_retry("launched-1")
        self._historical_child("launched-1")
        self.assertEqual(len(launches), 2)
        snapshots = {
            run_id: self.state["workers"][run_id]["request_snapshot"]["metadata"]["workspace_launch_head"]
            for run_id in ("run-1", "launched-1", "launched-2")
        }
        self.assertEqual(snapshots, {"run-1": self.base, "launched-1": self.base, "launched-2": first})

    def test_replacement_that_cannot_read_its_checkout_has_no_baseline_not_its_parents(self) -> None:
        state: dict[str, Any] = {"worker_worktrees": {"leases": {self.TASK_ID: {"workspace_launch_head": self.base}}}}
        for name, workspace in (("no path", {}), ("gone", {"workspace_path": str(self.root / "gone")})):
            with self.subTest(name):
                request = DeliveryRequest(
                    agent_id="claude",
                    provider="claude",
                    delivery_mode="claude_cli",
                    message="go",
                    task_id=self.TASK_ID,
                    reason="owned_ready_dispatch",
                    metadata={"workspace_launch_head": self.base, **workspace},
                )
                worker_workspace.record_workspace_launch_head(state, request)
                self.assertNotIn("workspace_launch_head", request.metadata)
                self.assertNotIn("workspace_launch_head", state["worker_worktrees"]["leases"][self.TASK_ID])

    def test_retry_child_on_a_moved_event_is_not_credited(self) -> None:
        for number, (name, move) in enumerate(self.MOVED_EVENTS):
            with self.subTest(name):
                self._launch_spy()
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                self._finished_retry_child()
                self._commit(f"moved-{number}.txt")
                self._set_task(status="blocked", waiting_for="Codex")
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                self.assertEqual(self._proof().reason, "queue_event_not_bound_to_run")
                self._poll()
                self._assert_not_credited()
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
                self._set_task(status="in_progress")
                self.task.pop("waiting_for", None)
                self._write_board()
                _git_run(self.worktree, "reset", "--quiet", "--hard", self.base)

    def test_retry_child_keeps_every_other_handoff_refusal(self) -> None:
        def failed_runner(_: Any) -> None:
            Path(self.worker["runner_status_path"]).write_text(json.dumps(self.FAILED_RUNNER), encoding="utf-8")

        for name, change, expected in (
            ("owner moved", lambda _: self._set_task(owner="Codex"), "not_owner_execution"),
            ("reviewer moved", lambda _: self._set_task(reviewer="Gemini"), "reviewer_moved_since_dispatch"),
            ("helper claim", lambda _: self._set_task(helper_execution_lease={"run_id": "x"}), "helper_claim_present"),
            ("dirty", lambda wt: (wt / "dirt.txt").write_text("x\n", encoding="utf-8"), "seal_rejected:owner_dirty"),
            ("wrong branch", lambda wt: _git_run(wt, "checkout", "--quiet", "-b", "elsewhere"), "checkout_unverified"),
            ("protection drift", lambda _: self._set_task(protected_paths=["guarded/zone"]), "protected_policy_drift"),
            ("failed runner", failed_runner, "runner_not_successful"),
        ):
            with self.subTest(name):
                self._launch_spy()
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                self._finished_retry_child()
                self._commit()
                self._set_task(status="blocked", waiting_for="Codex")
                change(self.worktree)
                self.assertEqual(self._proof().reason, expected)
                for command in (("checkout", "--quiet", self.BRANCH), ("reset", "--quiet", "--hard", self.base), ("clean", "-fdq")):
                    _git_run(self.worktree, *command)
                _git_run(self.worktree, "branch", "-q", "-D", "elsewhere") if name == "wrong branch" else None
                self._set_task(owner="Claude", reviewer="Codex", status="in_progress")
                for field in ("waiting_for", "helper_execution_lease", "protected_paths"):
                    self.task.pop(field, None)
                self._write_board()

    # --- the registry path, one id, and which checkout it means now

    def _source_through_symlink(self) -> Path:
        link = self.root / "source-link"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(self.repo, target_is_directory=True)
        self.config["coordination"]["repositories"]["pantheon"]["local_path"] = str(link)
        return link

    def _repoint(self, link: Path, target: Path) -> None:
        link.unlink()
        link.symlink_to(target, target_is_directory=True)

    def _assert_refused_for_its_checkout(self, worker: dict[str, Any]) -> None:
        self.assertEqual(worker["status"], "superseded")
        self.assertIn("is not a worktree of its current source", worker["last_error"])

    def test_retry_fallback_and_resume_refuse_a_source_that_became_another_checkout(self) -> None:
        launches = self._launch_spy()
        with self.subTest("retry"):
            link = self._source_through_symlink()
            self._dispatch(runner=self.FAILED_RUNNER)
            self._park_for_retry()
            self._repoint(link, self._side_checkout())
            board = self.status_file.read_bytes()
            self._poll()
            self._assert_refused_before_launch(launches, board)
            self._assert_refused_for_its_checkout(self.state["workers"]["run-1"])
        with self.subTest("fallback"):
            link = self._source_through_symlink()
            self._dispatch_failed()
            self.worker.update(mode="file_inbox", status="manual_pending", pid=None)
            self._repoint(link, self._side_checkout())
            self.assertTrue(supervisor.supersede_worker_without_execution_authority(
                self.config, self.state, self.worker,
            ))
            self.assertEqual(launches, [])
            self._assert_refused_for_its_checkout(self.worker)
        with self.subTest("resume"):
            link = self._source_through_symlink()
            self._dispatch(runner=self.FAILED_RUNNER)
            self._repoint(link, self._side_checkout())
            self._poll_approved_resume({}, status="suspended_approval").assert_not_called()
            self._assert_refused_for_its_checkout(self.state["workers"]["run-1"])

    def test_final_launch_refuses_a_source_that_became_another_checkout(self) -> None:
        launches = self._launch_spy()
        link = self._source_through_symlink()
        self.state = {
            "workers": {},
            "queue": {"events": {}},
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
        }
        self._process_with_board_change_during_prepare(lambda: self._repoint(link, self._side_checkout()))
        self.assertEqual(launches, [])
        event = self.state["queue"]["events"]["evt-1"]
        self.assertEqual(event["status"], "failed", event)
        self.assertIn("Worker launch refused: prepared checkout", event["error"])

    def test_another_path_to_the_same_checkout_still_launches(self) -> None:
        launches = self._launch_spy()
        link = self._source_through_symlink()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        alias = self.root / "another-name"
        alias.symlink_to(self.repo, target_is_directory=True)
        self._repoint(link, alias)
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1, self.state["queue"])
        self.assertEqual(self.state["workers"]["launched-1"]["queue_event_id"], "evt-1")

    def test_launch_guard_refuses_what_it_cannot_tie_to_the_current_source(self) -> None:
        self._dispatch()
        prepared = self.worker["request_snapshot"]["metadata"]
        guard = supervisor.launch_protection_refusal
        self.assertIsNone(guard(self.config, self.task, prepared))
        (self.worktree / "subdir").mkdir()
        for name, metadata, expected in (
            ("no path", {**prepared, "workspace_path": ""}, "(none recorded)"),
            ("missing path", {**prepared, "workspace_path": str(self.root / "gone")}, "is not a worktree"),
            ("inside the checkout", {**prepared, "workspace_path": str(self.worktree / "subdir")}, "is not a worktree"),
            ("the other checkout", {**prepared, "workspace_path": str(self._side_checkout())}, "is not a worktree"),
        ):
            with self.subTest(name):
                self.assertIn(expected, guard(self.config, self.task, metadata) or "")
        with self.subTest("source unresolved"):
            refusal = guard(self.config, {**self.task, "repository": "absent_checkout"}, prepared)
            self.assertIn("has no current source", refusal or "")
        with self.subTest("not a prepared checkout"):
            self.assertIsNone(guard(self.config, self.task, {"protected_paths": []}))

    # --- the same bound event: the board withdraws what the old dispatch was given

    AUTHORITY_DRIFT = (
        ("owner moved", {"owner": "Codex"}),
        ("blocked for approval", {"status": "blocked", "next": "Waiting for user manual approval"}),
        ("in review", {"status": "review"}),
        ("approved", {"status": "review_approved"}),
        ("done", {"status": "done"}),
        ("reviewer moved", {"reviewer": "Gemini"}),
        ("non dispatchable", {"non_dispatchable": True}),
        ("human gate", {"gate_status": "pending_human_signoff"}),
        ("dependency open", {"depends_on": ["T-OPEN"]}),
        ("protection widened", {"protected_paths": ["guarded/zone"]}),
        ("protection invalid", {"protected_paths": "guarded/zone"}),
    )

    def _set_board_for_retry(self, fields: dict[str, Any]) -> None:
        self.other_tasks = [{"id": "T-OPEN", "status": "in_progress", "owner": "Codex", "reviewer": "Claude"}]
        self._set_task(**fields)

    def _assert_refused_before_launch(self, launches: list[Any], board: bytes) -> None:
        worker = self.state["workers"]["run-1"]
        self.assertEqual(launches, [])
        self.assertEqual(worker["status"], "superseded", worker.get("last_error"))
        self.assertIsNone(worker["next_retry_at"])
        self.assertEqual(worker["retry_count"], 1)
        self.assertNotIn("launched-1", self.state["workers"])
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")
        self.assertEqual(self.status_file.read_bytes(), board)
        self._poll()
        self.assertEqual(launches, [])

    def test_due_retry_needs_fresh_authority_while_its_event_stays_bound(self) -> None:
        launches = self._launch_spy()
        for name, fields in self.AUTHORITY_DRIFT:
            with self.subTest(name):
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                self._set_board_for_retry(fields)
                self.assertFalse(runtime_state.queue_event_moved_from_worker(self.state, self.worker))
                board = self.status_file.read_bytes()
                self._poll()
                self._assert_refused_before_launch(launches, board)
                self._set_task(owner="Claude", reviewer="Codex", status="in_progress", next="Working")
                for field in ("non_dispatchable", "gate_status", "depends_on", "protected_paths"):
                    self.task.pop(field, None)
                self.other_tasks = []
                self._write_board()

    def test_due_retry_from_a_slot_outside_its_logical_pool_does_not_launch(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self.worker["agent_id"] = "codex"
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_refused_before_launch(launches, board)

    def _poll_approved_resume(self, change: dict[str, Any], *, status: str) -> Any:
        """Answer this run's approval, then move the board after the tick has read it."""
        self.worker.update(status=status, session_id="session-1", last_approval_id="approval-0")
        history = [{"approval_id": "approval-1", "worker_run_id": "run-1", "decision": "allow", "status": "allowed"}]
        (self.root / "approval_queue.json").write_text(json.dumps({"pending": [], "history": history}), encoding="utf-8")

        def moved_mid_tick(*_: Any, **__: Any) -> bool:
            self._set_task(**change)
            return True

        with (
            mock.patch.object(supervisor, "provider_uses_claude_cli", side_effect=moved_mid_tick),
            mock.patch.object(supervisor, "resume_claude_worker", return_value={"command": []}) as resume,
        ):
            self._poll()
        return resume

    def test_approved_resume_needs_fresh_authority(self) -> None:
        for name, fields in (("owner moved", {"owner": "Codex"}), ("blocked", {"status": "blocked"}), ("gated", {"non_dispatchable": True})):
            with self.subTest(name):
                self._dispatch(runner=self.FAILED_RUNNER)
                resume = self._poll_approved_resume(fields, status="suspended_approval")
                resume.assert_not_called()
                self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")
                self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")
                self.task.pop("non_dispatchable", None)
                self._set_task(owner="Claude", status="in_progress")

    def test_approved_resume_stops_a_live_session_it_refuses(self) -> None:
        live = subprocess.Popen(["sleep", "300"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        self._dispatch()
        self.worker.update(pid=live.pid)
        (self.root / "runner-status.json").unlink()
        with mock.patch.object(supervisor, "terminate_worker_pid") as terminate:
            resume = self._poll_approved_resume({"owner": "Codex"}, status="waiting_approval")
        resume.assert_not_called()
        terminate.assert_called_with(live.pid)
        self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")

    def test_approved_resume_with_unchanged_authority_still_resumes(self) -> None:
        self._dispatch(runner=self.FAILED_RUNNER)
        resume = self._poll_approved_resume({}, status="suspended_approval")
        resume.assert_called_once()

    def test_authorized_inbox_retry_keeps_its_event_and_attempt_budget(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        # A real dispatch snapshot normalizes role names; the board keeps display names.
        snapshot = self.worker["request_snapshot"]["metadata"]["task"]
        snapshot.update(owner="claude", reviewer="codex")
        self._set_board_for_retry({"depends_on": []})
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1)
        child = self.state["workers"]["launched-1"]
        self.assertEqual((child["queue_event_id"], child["attempt_count"]), ("evt-1", 2))

    def test_due_retry_after_the_lineage_pushed_its_own_work_still_launches(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._commit()
        _git_run(self.worktree, "push", "--quiet", "origin", self.BRANCH)
        supervisor.runtime_ai_status._TASK_SHA_CACHE.clear()
        self._park_for_retry()
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1, self.state["queue"])
        self.assertEqual(self.state["workers"]["launched-1"]["attempt_count"], 2)

    def test_due_retry_waits_for_an_approval_opened_on_its_own_run(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        worker = self._park_for_retry()
        (self.root / "approval_queue.json").write_text(
            json.dumps({"pending": [{"approval_id": "a-1", "worker_run_id": "run-1"}], "history": []}), encoding="utf-8"
        )
        self._poll()
        self.assertEqual((launches, worker["status"]), ([], "retry_backoff"))
        (self.root / "approval_queue.json").write_text(json.dumps({"pending": [], "history": []}), encoding="utf-8")
        self._poll()
        self.assertEqual(launches, [])
        self.assertEqual(self.state["workers"]["run-1"]["status"], "failed")

    def _helper_lease(self, **fields: Any) -> dict[str, Any]:
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        return {"claimed_by": "Claude", "generation": 1, "lease_expires_at": expires, "run_id": "run-1", **fields}

    def _dispatch_helper_retry(self) -> None:
        self._set_task(owner="Codex", reviewer="Gemini", helper_execution_lease=self._helper_lease())
        self._dispatch(runner=self.FAILED_RUNNER)
        snapshot = self.worker["request_snapshot"]
        snapshot["reason"] = "helper_claim_dispatch"
        snapshot["metadata"]["task"].update(
            owner="Codex", reviewer="Gemini", helper_execution_lease=self._helper_lease()
        )
        self._park_for_retry()

    def test_due_helper_retry_keeps_only_its_own_live_claim_generation(self) -> None:
        launches = self._launch_spy()
        for name, lease in (
            ("generation moved", self._helper_lease(generation=2)),
            ("claimant moved", self._helper_lease(claimed_by="Gemini")),
            ("claim expired", self._helper_lease(lease_expires_at="2000-01-01T00:00:00Z")),
        ):
            with self.subTest(name):
                self._dispatch_helper_retry()
                self._set_task(helper_execution_lease=lease)
                self.assertTrue(supervisor.supersede_worker_without_execution_authority(
                    self.config, self.state, self.worker,
                ))
                self.assertEqual(launches, [])
                self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")
                self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")

    def test_due_helper_retry_with_its_claim_unchanged_still_needs_supervisor(self) -> None:
        launches = self._launch_spy()
        self._dispatch_helper_retry()
        self.assertIsNone(worker_failure_policy._execution_authority_refusal(self.config, self.worker))
        self._poll()
        self.assertEqual(launches, [])
        self.assertEqual(self.worker["status"], "superseded")
        self.assertNotIn("helper_execution_lease", supervisor.load_status(self.config)["tasks"][0])

    def test_retry_refused_by_the_persisted_tick_does_not_launch_or_return(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._persist()
        self._set_task(owner="Codex")
        board = self.status_file.read_bytes()
        state = self._tick(dispatch=False)
        self.assertEqual(launches, [])
        # A closed event leaves the queue with its run; only the audit record stays.
        self.assertEqual((state["workers"], state["queue"]["events"]), ({}, {}))
        self.assertEqual((self.root / "event_queue.jsonl").read_text(encoding="utf-8"), "")
        self.assertIn(
            "Worker superseded instead of starting execution",
            (self.root / "activity.jsonl").read_text(encoding="utf-8"),
        )
        self.assertEqual(self.status_file.read_bytes(), board)
        self._tick()
        self.assertEqual(launches, [])

    def test_cold_boot_with_a_moved_owner_does_not_launch_the_due_retry(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._persist()
        self._set_task(owner="Codex")
        state = self._tick(boot=True)
        self.assertEqual(launches, [])
        self.assertNotIn(state["workers"].get("run-1", {}).get("status"), {"retried", "retry_backoff"})

    def test_due_retry_on_a_moved_event_does_not_launch_or_touch_it(self) -> None:
        launches = self._launch_spy()
        for name, move in self.MOVED_EVENTS:
            with self.subTest(name):
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                board = self.status_file.read_bytes()
                self._poll()
                self._assert_stale_run_ended_without_side_effects(launches, before, board)

    def test_retry_still_backing_off_cannot_be_adopted_back_onto_a_reset_event(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry(due=False)
        record = self._requeue()
        before = dict(record)
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_stale_run_ended_without_side_effects(launches, before, board)

    def test_retry_with_a_model_cooldown_wait_on_a_moved_event_does_not_launch(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()[worker_failure_policy.model_rotation.DISPATCH_WAIT_KEY] = {
            "kind": "model_cooldown",
            "retry_at": "2000-01-01T00:00:00Z",
        }
        record = self._requeue()
        before = dict(record)
        board = self.status_file.read_bytes()
        self._poll()
        self._assert_stale_run_ended_without_side_effects(launches, before, board)

    def test_reset_event_reaches_a_fresh_dispatch_and_never_the_stale_parent(self) -> None:
        """The whole tick: poll, reconcile, prune, process_queue, poll."""
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._requeue()
        report = {"agent_adapters": {"claude": {"can_auto_deliver": True, "delivery_mode": "claude_cli"}}}
        # This host's own Claude processes are not this fixture's workers.
        host_scan = mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None)
        host_scan.start()
        self.addCleanup(host_scan.stop)
        supervisor.poll_workers(self.config, self.state, report)
        supervisor.reconcile_queue_records(self.config, self.state)
        supervisor.prune_event_queue(self.config, self.state)
        self.assertEqual(launches, [])
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "queued")
        supervisor.process_queue(self.config, self.state, report, base_cache={})
        self.assertEqual(len(launches), 1, self.state["queue"]["events"]["evt-1"])
        fresh = self.state["workers"]["launched-1"]
        self.assertIsNone(fresh.get("parent_run_id"))
        record = self.state["queue"]["events"]["evt-1"]
        self.assertEqual((record["status"], record["run_id"]), ("started", "launched-1"))
        self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")
        supervisor.poll_workers(self.config, self.state, report)
        self.assertEqual(len(launches), 1)

    # --- the final launch: authority read after a preparation that took its time

    PARENT_ID = "T-PARENT-001"

    # Each shape alone, on an otherwise ordinary blocked parent with no marker prose.
    PARENT_GATES = (
        ("gate status", {"gate_status": "pending_human_signoff"}, "human gate"),
        ("gate class", {"task_class": "human_gate"}, "human gate"),
        ("human roles", {"human_required_roles": ["Human/Ops"]}, "human gate"),
        ("waiting for human", {"waiting_for": "Human/Ops"}, "human gate"),
        ("approval required", {"requires_human_approval": True}, "human gate"),
        ("independent gate", {"credentials_gate": "pending"}, "human gate"),
        ("non dispatchable", {"non_dispatchable": True}, "non-dispatchable"),
    )
    PARENT_SOURCES = (
        ("source moved", {"repository": "side_repo"}, "current source"),
        ("source inferred elsewhere", {"repository": None, "artifacts": ["side-repo/diag.md"]}, "current source"),
        ("source unknown", {"repository": "org/unregistered"}, "source is unresolved"),
        (
            "source ambiguous",
            {"repository": None, "artifacts": ["side-repo/a.md", "front-ai-trading-system/b.md"]},
            "source is unresolved",
        ),
    )
    PARENT_REFUSALS = PARENT_GATES + PARENT_SOURCES

    def _side_checkout(self) -> Path:
        """A second synthetic checkout and bare origin, registered under the fixture's root."""
        side = self.root / "side-checkout"
        if not side.exists():
            origin = self.root / "side-origin.git"
            origin.mkdir()
            _git_run(origin, "init", "--bare", "--quiet")
            side.mkdir()
            _git_run(side, "init", "--quiet", "-b", "dev")
            _git_run(side, "config", "user.email", "test@pantheon.local")
            _git_run(side, "config", "user.name", "Test Runner")
            (side / "README.md").write_text("side\n", encoding="utf-8")
            _git_run(side, "add", "README.md")
            _git_run(side, "commit", "--quiet", "-m", "side base")
            _git_run(side, "remote", "add", "origin", str(origin))
            _git_run(side, "push", "--quiet", "-u", "origin", "dev")
        return side

    def _queue_capacity_sidecar(self, repository: str = "pantheon") -> None:
        protected = ["guarded/zone"]
        self.config["coordination"]["repositories"].update(
            {
                "side_repo": {
                    "repo": None,
                    "local_path": str(self._side_checkout()),
                    "default_branch": "dev",
                    "artifact_prefixes": ["side-repo/"],
                },
                # Another id of the one checkout `pantheon` names.
                "odayplus": {"repo": None, "local_path": str(self.repo), "default_branch": "dev"},
            }
        )
        self.task.update(
            task_class="sidecar",
            auto_created_by="capacity-controller",
            helper_parent=self.PARENT_ID,
            protected_paths=protected,
            repository=repository,
        )
        self.other_tasks = [
            {
                "id": self.PARENT_ID,
                "owner": "Claude",
                "reviewer": "Codex",
                "status": "blocked",
                "protected_paths": protected,
                "repository": repository,
            }
        ]
        self._write_board()
        self.state = {
            "workers": {},
            "queue": {"events": {}},
            "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
        }

    def _process_with_board_change_during_prepare(self, change: Any) -> None:
        prepare = supervisor.prepare_worker_workspace

        def prepared_then_changed(*args: Any, **kwargs: Any) -> Any:
            result = prepare(*args, **kwargs)
            change()
            self._write_board()
            return result

        # This host's own Claude processes are not this fixture's workers.
        with (
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(supervisor, "prepare_worker_workspace", side_effect=prepared_then_changed) as called,
        ):
            supervisor.process_queue(self.config, self.state, self.REPORT, base_cache={})
        called.assert_called_once()

    def test_final_launch_refuses_what_changed_after_preparation(self) -> None:
        launches = self._launch_spy()
        for name, target, fields, expected in (
            ("parent widened", "parent", {"protected_paths": ["guarded/zone", "private/new-zone"]}, "does not carry"),
            ("parent lane moved", "parent", {"owner": "Codex"}, "parent's selected owner"),
            ("parent frozen", "parent", {"frozen_evidence_base_sha": "8e5872544bff88d421a1923c7957ca6b12429ce2"}, "frozen"),
            ("parent manual gate", "parent", {"next": "Waiting for manual approval"}, "human or manual gate"),
            ("child widened", "child", {"protected_paths": ["guarded/zone", "private/new-zone"]}, "prepared without"),
            ("child source moved", "child", {"repository": "side_repo"}, "current source"),
            *((f"parent {name}", "parent", fields, expected) for name, fields, expected in self.PARENT_REFUSALS),
        ):
            with self.subTest(name):
                self._queue_capacity_sidecar()
                record = self.other_tasks[0] if target == "parent" else self.task
                self._process_with_board_change_during_prepare(lambda r=record, f=fields: r.update(f))
                self.assertEqual(launches, [])
                event = self.state["queue"]["events"]["evt-1"]
                self.assertEqual(event["status"], "failed", event)
                self.assertIn("Worker launch refused", event["error"])
                self.assertIn(expected, event["error"])

    def test_final_launch_keeps_an_unchanged_sidecar_and_a_narrowed_parent(self) -> None:
        launches = self._launch_spy()
        self._queue_capacity_sidecar()
        self._process_with_board_change_during_prepare(lambda: self.other_tasks[0].update(protected_paths=[]))
        self.assertEqual(len(launches), 1, self.state["queue"]["events"]["evt-1"])
        self.assertEqual(launches[0][1].metadata["protected_paths"], ["guarded/zone"])

    def _move_sidecar_source(self, repository: str) -> None:
        self.task.update(repository=repository)
        self.other_tasks[0].update(repository=repository)

    def test_final_launch_refuses_child_and_parent_that_moved_together(self) -> None:
        launches = self._launch_spy()
        self._queue_capacity_sidecar()
        self._process_with_board_change_during_prepare(lambda: self._move_sidecar_source("side_repo"))
        self.assertEqual(launches, [])
        event = self.state["queue"]["events"]["evt-1"]
        self.assertEqual(event["status"], "failed", event)
        self.assertIn("Worker launch refused: capacity sidecar was prepared in pantheon", event["error"])

    def test_final_launch_keeps_one_source_named_by_another_id(self) -> None:
        launches = self._launch_spy()
        for name, change in (
            ("parent only", lambda: self.other_tasks[0].update(repository="odayplus")),
            ("child only", lambda: self.task.update(repository="odayplus")),
            ("both", lambda: self._move_sidecar_source("odayplus")),
        ):
            with self.subTest(name):
                launches.clear()
                self._queue_capacity_sidecar()
                self._process_with_board_change_during_prepare(change)
                self.assertEqual(len(launches), 1, self.state["queue"]["events"]["evt-1"])
                self.assertEqual(launches[0][1].metadata["repository_id"], "pantheon")

    def test_final_launch_keeps_an_unchanged_nondefault_source(self) -> None:
        launches = self._launch_spy()
        self._queue_capacity_sidecar("side_repo")
        self._process_with_board_change_during_prepare(lambda: None)
        self.assertEqual(len(launches), 1, self.state["queue"]["events"]["evt-1"])
        metadata = launches[0][1].metadata
        self.assertEqual(metadata["repository_id"], "side_repo")
        self.assertTrue(Path(metadata["workspace_path"]).is_relative_to(self.root / "worktrees" / "side-repo"))

    def test_sidecar_retry_fallback_and_resume_refuse_every_source_move(self) -> None:
        launches = self._launch_spy()
        for name, change in (
            ("child only", lambda: self.task.update(repository="side_repo")),
            ("both", lambda: self._move_sidecar_source("side_repo")),
        ):
            with self.subTest(f"retry, {name}"):
                self._queue_capacity_sidecar()
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                change()
                self._write_board()
                board = self.status_file.read_bytes()
                self._poll()
                self._assert_refused_before_launch(launches, board)
            with self.subTest(f"fallback, {name}"):
                self._queue_capacity_sidecar()
                self._dispatch_failed()
                self.worker.update(mode="file_inbox", status="manual_pending", pid=None)
                change()
                self._write_board()
                board = self.status_file.read_bytes()
                superseded = supervisor.supersede_worker_without_execution_authority(self.config, self.state, self.worker)
                self.assertTrue(superseded)
                self.assertEqual(launches, [])
                self.assertEqual(self.worker["status"], "superseded")
                self.assertEqual(self.status_file.read_bytes(), board)
            with self.subTest(f"resume, {name}"):
                self._queue_capacity_sidecar()
                self._dispatch(runner=self.FAILED_RUNNER)
                change()
                resume = self._poll_approved_resume({}, status="suspended_approval")
                resume.assert_not_called()
                self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")

    def test_sidecar_retry_fallback_and_resume_keep_an_unchanged_nondefault_source(self) -> None:
        launches = self._launch_spy()
        self._queue_capacity_sidecar("side_repo")
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1)
        self.assertEqual(self.state["workers"]["launched-1"]["queue_event_id"], "evt-1")
        self.assertEqual(launches[0][1].metadata["repository_id"], "side_repo")

        launches.clear()
        self._queue_capacity_sidecar("side_repo")
        self._dispatch(status="manual_pending")
        self.worker.update(mode="file_inbox", pid=None)
        self.assertFalse(supervisor.supersede_worker_without_execution_authority(self.config, self.state, self.worker))
        self.assertEqual(launches, [])
        self.assertEqual(self.worker["status"], "manual_pending")

        self._queue_capacity_sidecar("side_repo")
        self._dispatch(runner=self.FAILED_RUNNER)
        self._poll_approved_resume({}, status="suspended_approval").assert_called_once()

    def test_due_sidecar_retry_needs_its_parent_authority_too(self) -> None:
        launches = self._launch_spy()
        for name, fields in (
            ("parent widened", {"protected_paths": ["guarded/zone", "private/new-zone"]}),
            ("parent lane moved", {"owner": "Codex"}),
            ("parent frozen", {"frozen_evidence_base_sha": "8e5872544bff88d421a1923c7957ca6b12429ce2"}),
            ("parent manual gate", {"next": "Waiting for manual approval"}),
            *((f"parent {name}", fields) for name, fields, _ in self.PARENT_REFUSALS),
        ):
            with self.subTest(name):
                self._queue_capacity_sidecar()
                self._dispatch(runner=self.FAILED_RUNNER)
                self._park_for_retry()
                self.other_tasks[0].update(fields)
                self._write_board()
                board = self.status_file.read_bytes()
                self._poll()
                self._assert_refused_before_launch(launches, board)

    def test_due_sidecar_retry_under_an_ordinary_blocked_parent_launches(self) -> None:
        launches = self._launch_spy()
        self._queue_capacity_sidecar()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self.other_tasks[0].update(blocked_reason="upstream API defect", waiting_for="Codex")
        self._write_board()
        self._authorized_inbox_retry()
        self.assertEqual(len(launches), 1)
        self.assertEqual(self.state["workers"]["launched-1"]["queue_event_id"], "evt-1")

    def test_sidecar_file_inbox_retry_needs_its_parent_authority_too(self) -> None:
        launches = self._launch_spy()
        for name, fields, expected in self.PARENT_REFUSALS:
            with self.subTest(name):
                self._queue_capacity_sidecar()
                self._dispatch_failed()
                self.worker.update(mode="file_inbox", status="manual_pending", pid=None)
                self.other_tasks[0].update(fields)
                self._write_board()
                board = self.status_file.read_bytes()
                superseded = supervisor.supersede_worker_without_execution_authority(self.config, self.state, self.worker)
                self.assertTrue(superseded)
                self.assertEqual(launches, [])
                self.assertEqual(self.worker["status"], "superseded")
                self.assertIn(expected, self.worker["last_error"])
                self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")
                self.assertEqual(self.status_file.read_bytes(), board)

        self._queue_capacity_sidecar()
        self._dispatch(status="manual_pending")
        self.worker.update(mode="file_inbox", pid=None)
        self.assertFalse(supervisor.supersede_worker_without_execution_authority(self.config, self.state, self.worker))
        self.assertEqual(launches, [])
        self.assertEqual(self.worker["status"], "manual_pending")

    def test_sidecar_approved_resume_needs_its_parent_authority_too(self) -> None:
        for name, fields, _ in self.PARENT_REFUSALS:
            with self.subTest(name):
                self._queue_capacity_sidecar()
                self._dispatch(runner=self.FAILED_RUNNER)
                self.other_tasks[0].update(fields)
                resume = self._poll_approved_resume({}, status="suspended_approval")
                resume.assert_not_called()
                self.assertEqual(self.state["workers"]["run-1"]["status"], "superseded")

        self._queue_capacity_sidecar()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._poll_approved_resume({}, status="suspended_approval").assert_called_once()

    # --- the persisted tick: real run_once over real files, spied at adapter.deliver

    REPORT = {"agent_adapters": {"claude": {"can_auto_deliver": True, "delivery_mode": "claude_cli"}}}

    def _tick(self, *, boot: bool = False, dispatch: bool = True, ready: bool = False, rescan: bool = False) -> dict[str, Any]:
        """One whole supervisor cycle, from the state file back to the state file.

        Only stages unrelated to the queue are stubbed. Load, boot, poll, reconcile,
        prune, process_queue, the second poll and the final save are the real ones.
        """
        stubs = {
            "write_supervisor_pid": None,
            "continue_or_skip_empty": None,
            "load_provider_report": self.REPORT,
            "sync_coordination_files": False,
            "refresh_chair_review_state": False,
            "auto_materialize_discussion_planning": False,
            "load_discussion_planning_state": None,
            "discussion_planning_is_active": False,
            "chair_review_failure_loop_details": [],
            "dispatch_ready_tasks": False,
            "dispatch_chair_review": False,
            "dispatch_underutilization_sidecars": False,
            "consume_human_continuation_approvals": False,
            "agent_auto_dispatch_block_reason": None,
            "sync_github_bus": False,
            "check_branch_drift": False,
            "prune_orphan_worktrees": False,
            "maybe_auto_commit_archive": False,
            "refresh_dashboard_runtime_artifacts": None,
            "log_runtime_summary": None,
            "watchdog_safe_mode_active": not dispatch,
            # Provenance and the control-plane check read the real checkout and any
            # inherited config path; neither has anything to do with the queue.
            "runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "loaded_runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "check_control_plane": False,
        }
        if ready:
            # The real ready dispatcher, without this host's own workers.
            del stubs["dispatch_ready_tasks"]
            stubs["scan_live_worker_pids_by_agent"] = {}
        if rescan:
            # ``events.enqueue_runtime_events``: the state is read again before the poll.
            stubs.update(enqueue_runtime_events_enabled=True, run_scan=False)
        patchers = [
            mock.patch.object(supervisor, name, return_value=value)
            for name, value in stubs.items()
            if hasattr(supervisor, name)
        ]
        patchers.append(mock.patch.object(supervisor, "_BOOT_RECONCILED", not boot))
        patchers.append(
            mock.patch.object(supervisor.release_lease_integration, "process_release_lease_issuance", return_value=False)
        )
        for patcher in patchers:
            patcher.start()
        try:
            supervisor.run_once(self.config, watch=rescan, once=True)
        finally:
            for patcher in patchers:
                patcher.stop()
        return runtime_state.load_runtime_state(self.config)

    def _persist(self) -> None:
        runtime_state.save_runtime_state(self.config, self.state)

    def _persisted_record(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return (state or runtime_state.load_runtime_state(self.config))["queue"]["events"]["evt-1"]

    def _persist_bound_then_reset(self) -> dict[str, Any]:
        """Bound on disk first, so the reset has a stale record to win against."""
        self._persist()
        record = self._requeue()
        self._persist()
        return dict(record)

    def test_tick_does_not_retry_a_reset_event_and_dispatches_it_fresh_once(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        before = self._persist_bound_then_reset()
        board = self.status_file.read_bytes()

        # Execution held back: the reset must hold through the whole persisted cycle.
        state = self._tick(boot=True, dispatch=False)
        self.assertEqual(launches, [])
        self.assertEqual(self._persisted_record(state), before)
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
        self.assertEqual(self.status_file.read_bytes(), board)

        state = self._tick()
        self.assertEqual(len(launches), 1)
        record = self._persisted_record(state)
        self.assertEqual((record["status"], record["run_id"], record["lease_owner"]), ("started", "launched-1", "launched-1"))
        self.assertEqual(record["attempt_count"], before.get("attempt_count", 0) + 1)
        self.assertIsNone(state["workers"]["launched-1"].get("parent_run_id"))
        self.assertEqual(state["workers"]["launched-1"]["status"], "running")

        state = self._tick()
        self.assertEqual(len(launches), 1, "the new binding stops any second launch")
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")

    def test_boot_reconcile_does_not_settle_or_retake_a_reset_event(self) -> None:
        launches = self._launch_spy()
        for runner, status in ((self.FAILED_RUNNER, "running"), (None, "stalled")):
            with self.subTest(status):
                self._dispatch(runner=runner, status=status)
                before = self._persist_bound_then_reset()
                state = self._tick(boot=True, dispatch=False)
                self.assertEqual(launches, [])
                self.assertEqual(self._persisted_record(state), before)
                self.assertIn(state["workers"]["run-1"]["status"], {"failed", "superseded"})
                Path(self.config["paths"]["state_file"]).unlink()

    def test_boot_reset_of_an_orphaned_start_survives_the_terminal_run_that_names_it(self) -> None:
        """The holder is gone; an old failed run naming the event must not finish it."""
        launches = self._launch_spy()
        self._dispatch(status="failed", runner=self.FAILED_RUNNER)
        self.worker["last_error"] = "old failure"
        self.state["queue"]["events"]["evt-1"].update(run_id="run-gone", lease_owner="run-gone")
        self._persist()
        self.assertEqual(self._persisted_record()["status"], "started")

        state = self._tick(boot=True, dispatch=False)
        record = self._persisted_record(state)
        self.assertEqual(record["status"], "queued")
        self.assertIn("boot reconciliation", record["requeue_reason"])
        self.assertEqual(launches, [])

        state = self._tick()
        self.assertEqual(len(launches), 1)
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")
        self.assertNotIn("error", self._persisted_record(state))

    def test_late_completion_from_a_pre_reset_snapshot_does_not_consume_the_reset(self) -> None:
        """The real finalizer on a stale snapshot, saved after the reset, then a real tick."""
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._persist()
        stale = runtime_state.load_runtime_state(self.config)
        current = runtime_state.load_runtime_state(self.config)
        supervisor._reset_queue_record_for_redispatch(current["queue"]["events"]["evt-1"], reason="redispatch")
        runtime_state.save_runtime_state(self.config, current)

        stale["workers"]["run-1"]["status"] = "completed"
        supervisor.finalize_queue_event_record(self.config, stale, stale["workers"]["run-1"], "completed")
        self.assertEqual(stale["queue"]["events"]["evt-1"]["status"], "completed", "that snapshot still holds it")
        runtime_state.save_runtime_state(self.config, stale)
        record = self._persisted_record()
        self.assertEqual(record["status"], "queued")
        self.assertNotIn("lease_owner", record)

        state = self._tick()
        self.assertEqual(len(launches), 1, "returned work is dispatched, not pruned")
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")

    def _same_second(self) -> Any:
        """Pin both clocks the producers read: reset, and process_queue's attempt."""
        second = "2026-11-05T00:00:05Z"
        patchers = [mock.patch.object(owner, "utc_now", return_value=second) for owner in (runtime_state, supervisor)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return second

    def test_second_reset_in_the_same_second_after_a_real_attempt_holds_for_both_writers(self) -> None:
        launches = self._launch_spy()
        self._dispatch(status="failed", runner=self.FAILED_RUNNER)
        second = self._same_second()
        self._persist_bound_then_reset()
        self._tick()
        self.assertEqual(len(launches), 1)
        state_file = Path(self.config["paths"]["state_file"])
        attempted_bytes = state_file.read_bytes()
        attempted = self._persisted_record()
        self.assertEqual(attempted["lease_owner"], "launched-1")
        self.assertEqual((attempted["last_attempt_at"], attempted["requeued_at"]), (second, second))

        for name, reset_last in (("stale writes last", False), ("reset writes last", True)):
            with self.subTest(name):
                state_file.write_bytes(attempted_bytes)
                reset = runtime_state.load_runtime_state(self.config)
                stale = runtime_state.load_runtime_state(self.config)
                supervisor._reset_queue_record_for_redispatch(reset["queue"]["events"]["evt-1"], reason="second")
                for writer in (stale, reset) if reset_last else (reset, stale):
                    runtime_state.save_runtime_state(self.config, writer)
                state = runtime_state.load_runtime_state(self.config)
                record = self._persisted_record(state)
                self.assertEqual((record["status"], record["requeue_reason"]), ("queued", "second"))
                self.assertEqual(record["requeued_at"], second)
                self.assertNotIn("lease_owner", record)
                self.assertTrue(runtime_state.queue_event_moved_from_worker(state, state["workers"]["launched-1"]))

    def test_stale_attempt_finishing_late_does_not_take_the_event_from_a_newer_attempt(self) -> None:
        """Reset, launch, reset, launch, all in one second; then the first launch's snapshot ends."""
        launches = self._launch_spy()
        self._dispatch(status="failed", runner=self.FAILED_RUNNER)
        self._same_second()
        self._persist_bound_then_reset()
        self._tick()
        self.assertEqual(len(launches), 1)
        stale = runtime_state.load_runtime_state(self.config)

        current = runtime_state.load_runtime_state(self.config)
        supervisor._reset_queue_record_for_redispatch(current["queue"]["events"]["evt-1"], reason="second")
        current["workers"]["launched-1"].update(status="manual_pending", pid=999999)
        runtime_state.save_runtime_state(self.config, current)
        state = self._tick()
        self.assertEqual(len(launches), 2)
        self.assertEqual(state["workers"]["launched-1"]["status"], "superseded")
        newer = self._persisted_record(state)
        self.assertEqual(newer["lease_owner"], "launched-2")

        stale["workers"]["launched-1"]["status"] = "completed"
        supervisor.finalize_queue_event_record(self.config, stale, stale["workers"]["launched-1"], "completed")
        self.assertEqual(stale["queue"]["events"]["evt-1"]["status"], "completed", "that snapshot still holds it")
        runtime_state.save_runtime_state(self.config, stale)
        state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(self._persisted_record(state), newer)
        self.assertFalse(runtime_state.queue_event_moved_from_worker(state, state["workers"]["launched-2"]))
        self.assertTrue(runtime_state.queue_event_moved_from_worker(state, state["workers"]["launched-1"]))

        state = self._tick()
        self.assertEqual(len(launches), 2, "the newer attempt keeps the event and nothing launches again")
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-2")
        self.assertEqual(self._persisted_record(state)["status"], "started")

    def test_live_old_run_keeps_nothing_and_no_second_session_starts_beside_it(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        live = subprocess.Popen(["sleep", "300"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        (self.root / "runner-status.json").unlink()
        self.worker.update(pid=live.pid, last_heartbeat_at=supervisor.utc_now(), last_event_at=supervisor.utc_now())
        before = self._persist_bound_then_reset()

        state = self._tick(boot=True)
        self.assertEqual(launches, [])
        record = self._persisted_record(state)
        self.assertEqual(record, before, "no lease refresh, rebind or launch beside the live run")
        self.assertEqual(state["workers"]["run-1"]["status"], "running")

        # Gone: it holds nothing to settle, and the event is dispatched once.
        live.kill()
        live.wait()
        (self.root / "runner-status.json").write_text(json.dumps(self.FAILED_RUNNER), encoding="utf-8")
        state = self._tick()
        self.assertEqual(len(launches), 1)
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")
        self.assertIn(state["workers"]["run-1"]["status"], {"failed", "superseded"})

    def test_event_bound_to_another_run_survives_the_old_runs_whole_tick(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        holder = subprocess.Popen(["sleep", "300"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.state["workers"]["run-9"] = {
            **self.worker,
            "run_id": "run-9",
            "status": "running",
            "pid": holder.pid,
            "attempt_count": 2,
            "runner_status_path": str(self.root / "absent-runner-status.json"),
            "last_heartbeat_at": supervisor.utc_now(),
            "last_event_at": supervisor.utc_now(),
        }
        self.state["queue"]["events"]["evt-1"].update(run_id="run-9", lease_owner="run-9")
        self._persist()
        state = self._tick(boot=True)
        self.assertEqual(launches, [])
        record = self._persisted_record(state)
        self.assertEqual((record["status"], record["run_id"], record["lease_owner"]), ("started", "run-9", "run-9"))
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
        self.assertEqual(state["workers"]["run-9"]["status"], "running")

    def test_real_launch_interrupted_before_its_binding_recovers_without_a_duplicate(self) -> None:
        """The launch saved its worker, then the supervisor died before binding it."""
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self.worker["status"] = "failed"
        self._persist_bound_then_reset()
        real_start = supervisor.start_worker_for_request

        class Crash(Exception):
            pass

        def crash_after_launch(*args: Any, **kwargs: Any) -> Any:
            real_start(*args, **kwargs)
            raise Crash

        with mock.patch.object(supervisor, "start_worker_for_request", side_effect=crash_after_launch):
            with self.assertRaises(Crash):
                self._tick()
        self.assertEqual(len(launches), 1)
        state = runtime_state.load_runtime_state(self.config)
        record = self._persisted_record(state)
        fresh = state["workers"]["launched-1"]
        self.assertEqual(record["status"], "started", "the new run holds it, not the failed old one")
        self.assertNotIn("run_id", record)
        self.assertFalse(runtime_state.queue_event_moved_from_worker(state, fresh))
        self.assertTrue(runtime_state.queue_event_moved_from_worker(state, state["workers"]["run-1"]))

        state = self._tick(boot=True)
        self.assertEqual(len(launches), 1, "recovery does not deliver the work twice")
        self.assertEqual(state["workers"]["launched-1"]["status"], "running")

        # The queued shape of that same window: process_queue binds the real run.
        record = self._persisted_record(state)
        record["status"] = "queued"
        supervisor.process_queue(self.config, state, self.REPORT, base_cache={})
        self.assertEqual(len(launches), 1)
        self.assertEqual((record["status"], record["run_id"], record["lease_owner"]), ("started", "launched-1", "launched-1"))

    def test_tick_settles_a_bound_child_from_a_previous_release(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._historical_child()
        self._persist()
        state = self._tick(boot=True)
        self.assertEqual(len(launches), 1)
        self.assertEqual(state["workers"]["run-1"]["status"], "retried")
        child = state["workers"]["launched-1"]
        self.assertEqual(child["parent_run_id"], "run-1")
        self.assertFalse(runtime_state.queue_event_moved_from_worker(state, child))
        self.assertEqual(self._persisted_record(state)["status"], "started")

        # The child's own end still settles the event, through another whole tick.
        child.update(status="failed", last_error="ended", pid=999999)
        runtime_state.save_runtime_state(self.config, state)
        self.assertEqual(self._persisted_record()["status"], "failed")
        self._tick()
        self.assertEqual(len(launches), 1, "a settled event is not dispatched again")
        self.assertEqual(runtime_state.load_event_queue(self.config), [], "and prune removes it")

    def test_tick_credits_a_retry_childs_own_commit_and_leaves_the_blocker(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        anchor = self._commit("parent-anchor.txt")
        self._park_for_retry()
        self._historical_child()
        self._persist()
        state = self._tick(boot=True)
        self.assertEqual(len(launches), 1)
        child = state["workers"]["launched-1"]
        self.assertEqual(child["request_snapshot"]["metadata"]["workspace_launch_head"], anchor)
        self._commit("child-work.txt")
        self._set_task(status="blocked", waiting_for="Codex", next="Waiting on the integration decision.")
        board = self.status_file.read_bytes()
        marker = self.root / "child-runner-status.json"
        marker.write_text(json.dumps({"status": "completed", "exit_code": 0, "signal": None}), encoding="utf-8")
        child.update(pid=999999, runner_status_path=str(marker))
        runtime_state.save_runtime_state(self.config, state)

        state = self._tick(dispatch=False)

        # A settled record leaves the state with its event; the log keeps what it settled as.
        log = [json.loads(line) for line in (self.root / "activity.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            [entry["type"] for entry in log if entry.get("worker_run_id") == "launched-1"][-1],
            "worker_progress_recorded",
        )
        self.assertEqual(runtime_state.load_event_queue(self.config), [])
        self.assertEqual(len(launches), 1)
        self.assertEqual(self.status_file.read_bytes(), board)
        self.assertEqual(_git_run(self.origin, "rev-parse", self.BRANCH), self.base)

    def test_parked_run_on_a_moved_event_ends_without_resuming_or_blocking_dispatch(self) -> None:
        for status in ("suspended_approval", "waiting_approval", "manual_pending", "fallback"):
            with self.subTest(status), mock.patch.object(supervisor, "resume_claude_worker") as resume:
                launches = self._launch_spy()
                self._dispatch(status=status, runner=self.FAILED_RUNNER)
                self.worker.update(session_id="session-1", last_approval_id="approval-0")
                self._persist_bound_then_reset()
                history = [{"approval_id": "approval-1", "worker_run_id": "run-1", "decision": "allow", "status": "allowed"}]
                (self.root / "approval_queue.json").write_text(json.dumps({"pending": [], "history": history}), encoding="utf-8")
                state = self._tick()
                resume.assert_not_called()
                self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
                self.assertEqual(len(launches), 1)
                self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")
                (self.root / "approval_queue.json").write_text('{"pending": [], "history": []}', encoding="utf-8")
                (self.root / "event_queue.jsonl").write_text("", encoding="utf-8")
                Path(self.config["paths"]["state_file"]).unlink()

    def test_live_parked_run_on_a_moved_event_is_not_resumed(self) -> None:
        live = subprocess.Popen(["sleep", "300"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        self._dispatch(status="waiting_approval")
        self.worker.update(pid=live.pid, session_id="session-1", last_approval_id="approval-0")
        (self.root / "runner-status.json").unlink()
        self._requeue()
        history = [{"approval_id": "approval-1", "worker_run_id": "run-1", "decision": "allow", "status": "allowed"}]
        (self.root / "approval_queue.json").write_text(json.dumps({"pending": [], "history": history}), encoding="utf-8")
        with mock.patch.object(supervisor, "resume_claude_worker") as resume:
            self._poll()
        resume.assert_not_called()

    def test_stale_manual_requeue_stays_requeued_when_the_disk_brings_its_run_back(self) -> None:
        launches = self._launch_spy()
        self._dispatch(status="manual_pending")
        self._persist()
        self.assertTrue(
            supervisor.requeue_stale_manual_pending_worker(self.config, self.state, self.worker, reason="redeliver")
        )
        # The locked union restores the removed run from disk: not concurrent work,
        # and with no reset to read it would rebuild the event as manual_pending.
        self._persist()
        self.assertIn("run-1", self.state["workers"])
        record = self._persisted_record()
        self.assertEqual((record["status"], record["requeue_reason"]), ("queued", "redeliver"))
        state = self._tick()
        self.assertEqual(len(launches), 1)
        self.assertEqual(state["workers"]["run-1"]["status"], "superseded")
        self.assertEqual(self._persisted_record(state)["lease_owner"], "launched-1")

    def test_capacity_wait_after_a_reset_does_not_hand_the_event_back(self) -> None:
        """A cooldown launches nothing, so the reset is still outstanding."""
        launches = self._launch_spy()
        self._dispatch(status="failed", runner=self.FAILED_RUNNER)
        self._persist_bound_then_reset()
        rotation = supervisor.model_rotation
        wait = {
            "kind": "model_cooldown",
            "retry_at": "2999-01-01T00:00:00Z",
            "model": "fixture-model",
            "pool": sorted(rotation.POOLS)[0],
        }
        declined = (False, "cooling down", {"metadata": {rotation.DISPATCH_WAIT_KEY: wait}})
        with mock.patch.object(supervisor, "start_worker_for_request", return_value=declined):
            state = self._tick()
        self.assertEqual(launches, [])
        record = self._persisted_record(state)
        self.assertEqual(record["status"], "retry_backoff")
        self.assertEqual(record["attempt_count"], 1)
        self.assertTrue(runtime_state.queue_event_moved_from_worker(state, state["workers"]["run-1"]))

    def test_retry_lineage_keeps_the_event_across_generations(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        run_id = "run-1"
        for generation in range(1, 4):
            self._park_for_retry(run_id)
            self._historical_child(run_id)
            self.assertEqual(len(launches), generation, self.state["workers"][run_id].get("last_error"))
            self.assertEqual(self.state["workers"][run_id]["status"], "retried")
            run_id = f"launched-{generation}"
            child = self.state["workers"][run_id]
            self.assertFalse(runtime_state.queue_event_moved_from_worker(self.state, child))
            # A live child's heartbeat takes the lease and leaves the first run_id.
            self.state["queue"]["events"]["evt-1"]["lease_owner"] = run_id
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["run_id"], "run-1")
        settled = dict(self.state["workers"][run_id], status="running", pid=999999)
        self.state["workers"][run_id] = settled
        supervisor.finalize_queue_event_record(self.config, self.state, settled, "failed", "ended")
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "failed")

    def test_reset_after_generations_releases_the_whole_lineage(self) -> None:
        launches = self._launch_spy()
        self._dispatch(runner=self.FAILED_RUNNER)
        self._park_for_retry()
        self._historical_child()
        self._park_for_retry("launched-1")
        self._historical_child("launched-1")
        self._park_for_retry("launched-2")
        record = self._requeue()
        before = dict(record)
        self._poll()
        self.assertEqual(len(launches), 2)
        self.assertEqual(self.state["workers"]["launched-2"]["status"], "superseded")
        supervisor.reconcile_queue_records(self.config, self.state)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def test_ancestor_of_another_event_or_cycle_does_not_extend_the_lineage(self) -> None:
        self._dispatch()
        self.state["queue"]["events"]["evt-1"].update(run_id="older", lease_owner="older")
        self.state["workers"]["older"] = {"run_id": "older", "queue_event_id": "evt-1"}
        self.state["workers"]["other"] = {"run_id": "other", "queue_event_id": "evt-2", "parent_run_id": "older"}
        self.worker["parent_run_id"] = "other"
        self.assertTrue(runtime_state.queue_event_moved_from_worker(self.state, self.worker))
        self.state["workers"]["other"].update(queue_event_id="evt-1", parent_run_id="run-1")
        self.assertTrue(runtime_state.queue_event_moved_from_worker(self.state, self.worker))

    def _assert_failure_recorded(self, expected):
        task = {"id": self.TASK_ID, "owner": "Claude", "status": "in_progress"}
        self.assertEqual(worker_failure_policy.pending_dispatch_failure(
            self.state, task, "claude", config=self.config,
        ), expected)

    def _assert_moved_failure(self, launches, before, board):
        self._assert_failure_recorded(None)
        self.assertEqual(launches, [])
        self.assertEqual(self.state["workers"]["run-1"]["status"], "failed")
        self.assertEqual(self.status_file.read_bytes(), board)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)
        supervisor.reconcile_queue_records(self.config, self.state)
        self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def test_transient_failure_requires_a_supervisor_decision_only_while_bound(self) -> None:
        launches = self._launch_spy()
        self._dispatch_failed()
        self._poll()
        worker = self.state["workers"]["run-1"]
        self.assertEqual((worker["status"], worker["retry_count"]), ("failed", 0))
        self._assert_failure_recorded("run-1")
        self.assertEqual(launches, [])
        for name, move in self.MOVED_EVENTS:
            with self.subTest(name):
                self._dispatch_failed()
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                board = self.status_file.read_bytes()
                self._poll()
                self.assertEqual(self.state["workers"]["run-1"]["retry_count"], 0)
                self._assert_moved_failure(launches, before, board)

    def test_legacy_fallback_setting_cannot_launch_an_inbox(self) -> None:
        launches = self._launch_spy()
        self._dispatch_failed()
        self.config["worker_retry"].update(max_attempts=0, fallback_mode="file_inbox")
        self._poll()
        self.assertEqual(launches, [])
        self.assertEqual(self.state["workers"]["run-1"]["status"], "failed")
        self._assert_failure_recorded("run-1")
        for name, move in self.MOVED_EVENTS:
            with self.subTest(name):
                self._dispatch_failed()
                self.config["worker_retry"].update(max_attempts=0, fallback_mode="file_inbox")
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                board = self.status_file.read_bytes()
                self._poll()
                self._assert_moved_failure(launches, before, board)

    def test_parked_inbox_requires_fresh_authority(self) -> None:
        """Past poll's own settlement, which read the board at the start of the tick."""
        launches = self._launch_spy()
        for name, fields in (("owner moved", {"owner": "Codex"}), ("blocked", {"status": "blocked"})):
            with self.subTest(name):
                self._dispatch_failed()
                self.worker.update(mode="file_inbox", status="manual_pending", pid=None)
                self._set_task(**fields)
                superseded = supervisor.supersede_worker_without_execution_authority(self.config, self.state, self.worker)
                self.assertTrue(superseded)
                self.assertEqual(launches, [])
                self.assertEqual(self.worker["status"], "superseded")
                self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "completed")
                self._set_task(owner="Claude", status="in_progress")

    def test_exhaustion_requires_a_decision_before_reassignment(self) -> None:
        self._launch_spy()
        persist = self._enable_reassignment()
        self._dispatch_failed()
        self.config["worker_retry"].update(max_attempts=0)
        self._poll()
        self.assertEqual(self.state["workers"]["run-1"]["status"], "failed")
        self._assert_failure_recorded("run-1")
        persist.assert_not_called()
        for name, move in self.MOVED_EVENTS:
            with self.subTest(name):
                self._dispatch_failed()
                self.config["worker_retry"].update(max_attempts=0)
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                self._poll()
                persist.assert_not_called()
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def test_nontransient_failure_on_a_moved_event_does_not_reassign_or_finalize(self) -> None:
        self._launch_spy()
        persist = self._enable_reassignment()
        for name, move in self.MOVED_EVENTS:
            with self.subTest(name):
                self._dispatch_failed(log_line='"error": "authentication_failed"')
                record = self.state["queue"]["events"]["evt-1"]
                move(record)
                before = dict(record)
                self._poll()
                persist.assert_not_called()
                self.assertEqual(self.state["workers"]["run-1"]["status"], "failed")
                supervisor.reconcile_queue_records(self.config, self.state)
                self.assertEqual(self.state["queue"]["events"]["evt-1"], before)

    def _legacy_queue_retry(self):
        self._dispatch()
        self.state["workers"].clear()
        self.state["queue"]["events"]["evt-1"] = {
            "status": "retry_backoff", "next_retry_at": "2000-01-01T00:00:00Z", "attempt_count": 1,
        }

    def test_legacy_queue_timer_cannot_start_a_session_or_replay_after_restart(self):
        launches = self._launch_spy()
        self._legacy_queue_retry()
        supervisor.process_queue(self.config, self.state, self.REPORT)
        self.assertEqual(launches, [])
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "failed")
        self._assert_failure_recorded("evt-1")
        self._persist()
        self.state = self._tick()
        self.assertEqual(launches, [])
        self._assert_failure_recorded("evt-1")

    def test_agent_id_only_event_preserves_its_authority_checks(self):
        launches = self._launch_spy()
        self._legacy_queue_retry()
        event = dict(runtime_state.load_event_queue(self.config)[0])
        event["agent_id"] = event.pop("target_agent")
        record = self.state["queue"]["events"]["evt-1"]
        self.assertTrue(supervisor.retire_legacy_queue_retry(self.config, self.state, event, record, self.task))
        self._assert_failure_recorded("evt-1")
        self.assertEqual(launches, [])

    def test_legacy_timer_cannot_charge_a_new_owner_stage_or_helper(self):
        self._launch_spy()
        for fields in ({"owner": "Codex"}, {"status": "review"}, {"status": "review_approved"},
                       {"status": "done"}, {"owner": "Claude", "helper_execution_lease": {"claimed_by": "Codex"}}):
            with self.subTest(fields=fields):
                self._legacy_queue_retry()
                self._set_task(**{"owner": "Claude", "reviewer": "Codex", "status": "in_progress", **fields})
                event = dict(runtime_state.load_event_queue(self.config)[0])
                if "helper_execution_lease" in fields:
                    event["reason"] = "helper_claim_dispatch"
                record = self.state["queue"]["events"]["evt-1"]
                self.assertTrue(supervisor.retire_legacy_queue_retry(self.config, self.state, event, record, self.task))
                self.assertEqual(record["status"], "failed")
                self.assertEqual(self.state["provider_guardrails"]["task_failure_streaks"], {})

    def test_pruning_a_legacy_timer_keeps_an_existing_receipt(self):
        launches = self._launch_spy()
        self._legacy_queue_retry()
        worker_failure_policy.record_task_failure_streak(
            self.state, {"task_id": self.TASK_ID, "agent_id": "claude", "run_id": "new-run"},
            "launch failed", config=self.config)
        self._set_task(supervisor_retry="new-run")
        self.assertTrue(supervisor.prune_event_queue(self.config, self.state))
        self.assertNotIn("evt-1", self.state["queue"]["events"])
        self._assert_failure_recorded("new-run")
        self.assertEqual(launches, [])

    def test_prune_does_not_turn_a_failed_launch_into_ready_work(self):
        launches = self._launch_spy()
        self._legacy_queue_retry()
        self.assertTrue(supervisor.prune_event_queue(self.config, self.state))
        self.assertNotIn("evt-1", self.state["queue"]["events"])
        self._assert_failure_recorded("evt-1")
        supervisor.process_queue(self.config, self.state, self.REPORT)
        self.assertEqual(launches, [])

    def test_prelaunch_failure_is_bound_to_the_queued_attempt(self) -> None:
        persist = self._enable_reassignment()
        self._dispatch()
        self._requeue()
        attempt = {"provider": "claude", "agent_id": "claude", "task_id": self.TASK_ID, "queue_event_id": "evt-1", "run_id": None}
        self.assertEqual(worker_failure_policy.record_task_failure_streak(
            self.state, attempt, "launch failed", config=self.config,
        ), 1)
        self._assert_failure_recorded("evt-1")
        persist.assert_not_called()
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "queued")

    def test_canonical_blocker_history_and_roles_survive_a_credited_exit(self) -> None:
        self._blocked_after_real_commit()
        self._poll()
        board = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(board["blockers"], [self.blocker])
        record = board["tasks"][0]
        self.assertEqual(
            (record["status"], record["owner"], record["reviewer"], record["waiting_for"]),
            ("blocked", "Claude", "Codex", "Codex"),
        )
        self.assertNotIn("review_submission", record)
        self.assertNotIn("approved_head", record)

    def test_boot_reconciliation_stays_conservative(self) -> None:
        self._blocked_after_real_commit()
        supervisor.reconcile_runtime_on_boot(self.config, self.state)
        self.assertNotEqual(self.state["workers"]["run-1"].get("progress_outcome"), "incremental_progress")

    def test_classifier_keeps_ready_and_review_refusals_ahead_of_the_proof(self) -> None:
        worker = {"request_snapshot": {"reason": "owned_ready_dispatch", "metadata": {"task": {"id": "T", "head": "a"}}}}
        task = {"id": "T", "head": "a", "status": "in_progress"}
        classify = worker_failure_policy.successful_worker_exit_outcome
        self.assertEqual(classify(worker, task, terminal_statuses={"done"}), "no_progress")
        self.assertEqual(classify(worker, task, terminal_statuses={"done"}, local_handoff_verified=True), "incremental_progress")
        ready = {**task, "next": "ready for review"}
        self.assertEqual(classify(worker, ready, terminal_statuses={"done"}, local_handoff_verified=True), "no_progress")
        review = {"request_snapshot": {"reason": "review_ready_dispatch", "metadata": {"task": {"id": "T"}}}}
        self.assertEqual(classify(review, {**task, "status": "review"}, terminal_statuses={"done"}, local_handoff_verified=True), "no_progress")


class HungOwnerExitTests(unittest.TestCase):
    """A run stopped for being hung leaves its owner work that can be resumed.

    First seen on DEV-FIX-566894C65FA2F9DD: the poll signalled the stalled owner
    and settled its event in the same tick, so nobody backed up or sealed the two
    edited files and every later lease was refused. Real checkout, real runner,
    real lease gate.
    """

    TASK_ID = TerminalLocalHandoffPollTests.TASK_ID
    BRANCH = TerminalLocalHandoffPollTests.BRANCH
    setUp = TerminalLocalHandoffPollTests.setUp
    _write_board = TerminalLocalHandoffPollTests._write_board
    _set_task = TerminalLocalHandoffPollTests._set_task
    _commit = TerminalLocalHandoffPollTests._commit
    _prepare = TerminalLocalHandoffPollTests._dispatch
    _poll = TerminalLocalHandoffPollTests._poll
    _tick = TerminalLocalHandoffPollTests._tick
    _launch_spy = TerminalLocalHandoffPollTests._launch_spy
    REPORT = TerminalLocalHandoffPollTests.REPORT

    KINDS = {
        "stalled": ({"stall_after_seconds": 0, "hard_inactivity_seconds": 0}, "remained stalled"),
        "silent on disk": ({"stall_after_seconds": 9000, "hard_inactivity_seconds": 0.001}, "no storage activity"),
    }
    # Two files change. After the stop signal it writes again, but only once the test lets it go.
    HUNG_OWNER = (
        "import pathlib, signal, sys, time\n"
        "tree = pathlib.Path(sys.argv[1])\n"
        "def stop(*_):\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    while not pathlib.Path(sys.argv[3]).exists(): time.sleep(0.05)\n"
        "    (tree / 'README.md').write_text('finished edit\\n'); (tree / 'late.py').write_text('late = 1\\n')\n"
        "    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, stop); (tree / 'README.md').write_text('half an edit\\n')\n"
        "pathlib.Path(sys.argv[2]).touch(); time.sleep(120)\n"
    )

    # -- fixture ---------------------------------------------------------

    @staticmethod
    def _at(seconds: int) -> str:
        return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _in_progress_run(self, *, pushed: bool = True) -> None:
        self._prepare()
        self.worker["request_snapshot"]["reason"] = "owned_in_progress_dispatch"
        self.worker["started_at"] = self._at(-5)
        if pushed:
            self._commit()
            _git_run(self.worktree, "push", "--quiet", "origin", self.BRANCH)
            supervisor.runtime_ai_status._TASK_SHA_CACHE.clear()
        self.head = _git_run(self.worktree, "rev-parse", "HEAD")

    def _start_hung_owner(self) -> None:
        ready, self.may_exit = self.root / "ready", self.root / "may-exit"
        marker = self.root / "hung-status.json"
        env = {key: value for key, value in os.environ.items() if not key.startswith(("ORCH_", "PANTHEON_"))}
        config = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.runner, _ = supervisor.spawn_background_process(
            [sys.executable, "-c", self.HUNG_OWNER, str(self.worktree), str(ready), str(self.may_exit)],
            cwd=self.worktree,
            log_path=self.root / "hung.log",
            env={**env, "ORCH_CONFIG_PATH": str(self.root / "config.json")},
            run_id="run-1",
            heartbeat_path=self.root / "hung-heartbeat.json",
            status_path=marker,
        )
        self.addCleanup(self._end_hung_owner)
        self.worker.update(
            pid=self.runner.pid, runner_status_path=str(marker), last_event_at=self._at(-3600),
            last_disk_activity_at=self._at(-7200),
        )
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists())

    def _end_hung_owner(self) -> None:
        for pid in supervisor.worker_writer_pids({"pid": self.runner.pid, "workspace_path": str(self.worktree)}):
            os.kill(pid, signal.SIGKILL)
        self.runner.wait()

    def _poll_until_stopped(self) -> None:
        for _ in range(8):
            self._poll()
            if self.worker.get("supervisor_stop_reason") or self.worker["status"] == "failed":
                return
        self.fail(f"the hung run was never stopped: {self.worker['status']}")

    def _wait_for_exit(self) -> None:
        self.assertTrue(supervisor.worker_writers_are_alive(self.worker), "a writer must have outlived the stop so far")
        self.may_exit.touch()
        deadline = time.monotonic() + 60
        while supervisor.worker_writers_are_alive(self.worker) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(supervisor.worker_writers_are_alive(self.worker))

    def _activity(self, kind: str) -> list[dict[str, Any]]:
        path = self.root / "activity.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [entry for entry in map(json.loads, lines) if entry.get("type") == kind]

    def _backups(self) -> int:
        folder = self.root / ".orchestrator" / "worktree-dirt-backups"
        return len(list(folder.iterdir())) if folder.exists() else 0

    def _block(self) -> dict[str, Any] | None:
        return (self.state.get("worker_worktrees") or {}).get("handoff_blocks", {}).get(self.TASK_ID)

    def _lease(self, agent: str = "Claude", reason: str = "owned_in_progress_dispatch") -> tuple[bool, str | None]:
        request = DeliveryRequest(
            agent_id=agent.lower(), provider=agent.lower(), delivery_mode="test", message="go",
            task_id=self.TASK_ID, reason=reason, metadata={"task": dict(self.task)},
        )
        return supervisor.prepare_worker_workspace(
            self.config, self.state, request, queue_event_id="evt-next", target_agent=agent, base_cache={}
        )

    def _assert_owner_alone_can_resume(self) -> None:
        self.assertFalse(self._lease("Codex", "review_ready_dispatch")[0])
        leased, message = self._lease()
        self.assertTrue(leased, message)
        self.assertEqual(_git_run(self.worktree, "rev-parse", "HEAD"), self.head)

    def _queued(self) -> list[tuple[str, str]]:
        lines = (self.root / "event_queue.jsonl").read_text(encoding="utf-8").splitlines()
        return [(event["target_agent"], event["reason"]) for event in map(json.loads, lines)]

    def _dispatch_round(self) -> None:
        with (
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        ):
            supervisor.dispatch_ready_tasks(self.config, self.state, provider_report={})

    # -- the stop itself -------------------------------------------------

    def test_hung_owner_is_settled_and_sealed_once_after_its_last_write(self) -> None:
        for (kind, (limits, reason)), pushed in product(self.KINDS.items(), (True, False)):
            with self.subTest(kind=kind, pushed=pushed):
                self.setUp()
                self.config["supervisor"] = limits
                self._in_progress_run(pushed=pushed)
                self._start_hung_owner()
                self._poll_until_stopped()

                # Told to stop, still writing: nothing is settled, saved or handed over.
                for _ in range(2):
                    self.assertEqual(self.worker["status"], "stalled")
                    self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "started")
                    self.assertEqual((self._block(), self._backups()), (None, 0))
                    self._poll()
                self.assertFalse(self._lease()[0])

                self._wait_for_exit()
                backups = self._backups()  # a refused lease keeps its own copy
                self._poll()
                # A pushed commit is progress by the rule every dead stalled run is judged by.
                outcome = "completed" if pushed else "failed"
                self.assertEqual(self.worker["status"], outcome)
                self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], outcome)
                self.assertIn(reason, self.worker["supervisor_stop_reason"])
                if not pushed:
                    self.assertEqual(self.worker["last_error"], self.worker["supervisor_stop_reason"])
                self.assertEqual((self.worktree / "README.md").read_text(encoding="utf-8"), "finished edit\n")
                self.assertEqual((self._block()["reason"], self._block()["source_run_id"]), ("owner_dirty", "run-1"))
                self.assertEqual(self._block()["head_sha"], self.head)

                # Later polls and a restart add nothing.
                sealed = dict(self._block())
                self.state = json.loads(json.dumps(self.state))
                supervisor.reconcile_runtime_on_boot(self.config, self.state)
                for _ in range(3):
                    self._poll()
                self.assertEqual(self._block(), sealed)
                self.assertEqual(self._backups(), backups + 1)
                self.assertEqual(len(self._activity("worker_death_worktree_preserved")), 1)
                self.assertEqual(len(self._activity("worker_stop_requested")), 1)
                for _ in range(3):
                    self._dispatch_round()
                self.assertEqual(self._queued(), [("claude", "owned_in_progress_dispatch")])
                self._assert_owner_alone_can_resume()

    def test_restart_while_the_hung_owner_is_exiting_still_seals_it_once(self) -> None:
        for exited_first in (True, False):
            with self.subTest(exited_first=exited_first):
                self.setUp()
                self.config["supervisor"] = self.KINDS["stalled"][0]
                self._in_progress_run()
                self._start_hung_owner()
                self._poll_until_stopped()
                self.state = json.loads(json.dumps(self.state))
                self.worker = self.state["workers"]["run-1"]
                if exited_first:
                    self._wait_for_exit()
                supervisor.reconcile_runtime_on_boot(self.config, self.state)
                self._poll()
                if not exited_first:
                    self.assertEqual((self.worker["status"], self._block()), ("stalled", None))
                    self._wait_for_exit()
                for _ in range(2):
                    self._poll()
                self.assertIn(self.worker["status"], {"completed", "failed"})
                self.assertEqual(self._backups(), 1)
                self._assert_owner_alone_can_resume()

    def test_hung_run_waiting_for_a_decision_is_not_stopped_or_sealed(self) -> None:
        self.config["supervisor"] = self.KINDS["silent on disk"][0]
        pending = {"approval_id": "ap-1", "worker_run_id": "run-1", "status": "pending", "created_at": self._at(0)}
        queue = self.root / "approval_queue.json"
        undecided = json.dumps({"pending": [pending], "history": []})
        self._in_progress_run()
        self._start_hung_owner()
        # The request lands after this tick read the queue.
        read, first = supervisor.load_approval_state, [{"pending": [], "history": []}]
        queue.write_text(undecided, encoding="utf-8")
        with mock.patch.object(
            supervisor, "load_approval_state", side_effect=lambda config: first.pop() if first else read(config)
        ):
            self._poll()
        self.assertIsNone(self.worker.get("supervisor_stop_reason"))
        self.assertEqual(self._activity("worker_stop_requested"), [])

        # It lands after the stop: the run is held until someone decides.
        queue.write_text(json.dumps({"pending": [], "history": []}), encoding="utf-8")
        self._poll_until_stopped()
        queue.write_text(undecided, encoding="utf-8")
        self._wait_for_exit()
        for _ in range(2):
            self._poll()
            self.assertEqual((self.worker["status"], self._block(), self._backups()), ("stalled", None, 0))
            self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "started")
        denied = {**pending, "status": "resolved", "decision": "deny"}
        queue.write_text(json.dumps({"pending": [], "history": [denied]}), encoding="utf-8")
        self._poll()
        self.assertEqual((self._block()["reason"], self._backups()), ("owner_dirty", 1))

    def test_failed_backup_settles_the_run_without_a_seal(self) -> None:
        self.config["supervisor"] = self.KINDS["stalled"][0]
        self._in_progress_run(pushed=False)
        self._start_hung_owner()
        self._poll_until_stopped()
        self._wait_for_exit()
        refused = worker_workspace.QuarantineOutcome(False, "backup_failed", "disk full")
        with mock.patch.object(supervisor, "_quarantine_and_preserve_dirty_worktree", return_value=refused) as copy:
            for _ in range(3):
                self._poll()
        self.assertEqual(copy.call_count, 1)
        self.assertEqual((self.worker["status"], self._block()), ("failed", None))
        self.assertEqual(self._activity("worker_death_worktree_not_preserved")[0]["reason"], "backup_failed")
        self.assertFalse(self._lease()[0])
        self.assertEqual((self.worktree / "late.py").read_text(encoding="utf-8"), "late = 1\n")

    # -- whole supervisor cycles over the state file ----------------------

    def _reload(self, **tick: Any) -> None:
        """One real cycle from the state file; ``self.state`` is what a restart would read next."""
        self.state = self._tick(**tick)
        self.worker = self.state["workers"].get("run-1") or self.worker

    def _hung_owner_on_disk(self) -> Any:
        self.config["supervisor"] = self.KINDS["stalled"][0]
        self._in_progress_run(pushed=False)
        launches = self._launch_spy()
        self._start_hung_owner()
        self.worker["last_heartbeat_at"] = self._at(0)
        runtime_state.save_runtime_state(self.config, self.state)
        for _ in range(8):
            self._reload()
            if self.worker.get("supervisor_stop_reason"):
                return launches
        self.fail(f"the hung run was never stopped: {self.worker['status']}")

    def _wrapper_dies_first(self) -> None:
        os.kill(self.runner.pid, signal.SIGKILL)
        self.runner.wait()
        self.assertFalse(supervisor.pid_is_alive(self.runner.pid))
        self.assertTrue(supervisor.worker_writers_are_alive(self.worker), "the CLI outlived its wrapper")

    def _assert_still_held(self) -> None:
        self.assertEqual((self.worker["status"], self._block(), self._backups()), ("stalled", None, 0))
        self.assertEqual(self.state["queue"]["events"]["evt-1"]["status"], "started")

    def test_whole_cycles_seal_a_hung_owner_once_and_launch_it_once(self) -> None:
        launches = self._hung_owner_on_disk()
        self._wrapper_dies_first()
        for _ in range(2):
            self._reload(ready=True)
            self._assert_still_held()
        self._wait_for_exit()
        self._reload()
        self.assertEqual((self._block()["reason"], self._block()["source_run_id"]), ("owner_dirty", "run-1"))
        self.assertEqual((self._backups(), launches), (1, []))
        # The limit that stopped this run at once would stop its successor as well.
        self.config["supervisor"] = {"stall_after_seconds": 9000, "hard_inactivity_seconds": 0}
        for boot in (False, True, False, False, False, False):
            self._reload(boot=boot, ready=True)
        self.assertEqual([request.reason for _mode, request in launches], ["owned_in_progress_dispatch"])
        self.assertEqual(launches[0][1].metadata["workspace_path"], str(self.worktree))
        self.assertEqual(self._backups(), 1)
        self.assertEqual((self.worktree / "late.py").read_text(encoding="utf-8"), "late = 1\n")

    # The next two are reproduced here and not fixable in worker_lifecycle.py:
    # ``reconcile_runtime_on_boot`` settles a stopped run on its wrapper's PID
    # alone. It has to ask ``exit_is_held`` and leave a held run to the poll.
    @unittest.expectedFailure
    def test_boot_leaves_a_stopped_run_whose_cli_outlived_its_wrapper(self) -> None:
        self._hung_owner_on_disk()
        self._wrapper_dies_first()
        self._reload(boot=True)
        self._assert_still_held()

    @unittest.expectedFailure
    def test_boot_does_not_seal_a_stopped_run_ahead_of_its_open_decision(self) -> None:
        self._hung_owner_on_disk()
        self._wait_for_exit()
        pending = {"approval_id": "ap-1", "worker_run_id": "run-1", "status": "pending", "created_at": self._at(0)}
        queue = self.root / "approval_queue.json"
        queue.write_text(json.dumps({"pending": [pending], "history": []}), encoding="utf-8")
        real, open_decisions = supervisor.preserve_dead_worker_worktree, []

        def preserve(*args: Any, **kwargs: Any) -> Any:
            open_decisions.append(len(supervisor.load_approval_state(self.config)["pending"]))
            return real(*args, **kwargs)

        with mock.patch.object(supervisor, "preserve_dead_worker_worktree", side_effect=preserve):
            self._reload(boot=True)
        # The cycle itself denies what a gone wrapper asked for; only then is it settled.
        self.assertEqual(open_decisions, [0])
        self.assertEqual(self.worker["last_error"], self.worker["supervisor_stop_reason"])

    # -- runs that were settled without a seal -----------------------------

    def _settled_without_a_seal(self, *, trigger: str | None = "missing_process", run_id: str = "run-1") -> None:
        """Event settled, two edited files, no seal. ``trigger`` None: nothing was ever saved.

        A seal is skipped when the card named another owner at that moment.
        """
        self._in_progress_run()
        (self.worktree / "README.md").write_text("owner edit\n", encoding="utf-8")
        (self.worktree / "anchor.txt").write_text("staged edit\n", encoding="utf-8")
        _git_run(self.worktree, "add", "anchor.txt")
        (self.worktree / "anchor.txt").write_text("owner edit\n", encoding="utf-8")
        supervisor.observe_worker_worktree_activity(self.config, self.state, self.worker, self.task)
        self.worker.update(
            status="failed", pid=None, exit_code=143, runner_signal=15, runner_status="failed",
            runner_finished_at=self._at(0), last_event_at=self._at(0),
            last_error="Worker remained stalled for 759 seconds and was terminated for redispatch.",
        )
        Path(self.worker["runner_status_path"]).write_text(
            json.dumps({"status": "failed", "exit_code": 143, "signal": 15}), encoding="utf-8"
        )
        if trigger:
            elsewhere = {**self.task, "owner": "Codex", "reviewer": "Claude"}
            self.assertTrue(
                supervisor.preserve_dead_worker_worktree(
                    self.config, self.state, {**self.worker, "run_id": run_id}, task=elsewhere, trigger=trigger
                )
            )
        self.assertIsNone(self._block())
        self.state["queue"]["events"]["evt-1"]["status"] = "failed"

    def _assert_lease_refused_five_times(self) -> None:
        for _ in range(5):
            leased, message = self._lease()
            self.assertFalse(leased)
            self.assertIn("2 dirty changes", message)
        self.assertEqual(len(self._activity("dispatch_blocked_worktree_lease_escalated")), 1)

    def test_settled_unsealed_owner_is_refused_five_times_then_recovered_and_dispatched_once(self) -> None:
        for event_pruned in (False, True):
            with self.subTest(event_pruned=event_pruned):
                self.setUp()
                self._settled_without_a_seal()
                if event_pruned:
                    del self.state["queue"]["events"]["evt-1"]
                self._assert_lease_refused_five_times()
                backups = self._backups()

                self._poll()
                self.assertEqual((self._block()["reason"], self._block()["source_run_id"]), ("owner_dirty", "run-1"))
                self.assertEqual(self.worker["status"], "failed")
                self.state = json.loads(json.dumps(self.state))
                supervisor.reconcile_runtime_on_boot(self.config, self.state)
                for _ in range(3):
                    self._poll()
                    self._dispatch_round()
                self.assertEqual("evt-1" in self.state["queue"]["events"], not event_pruned)
                self.assertEqual(self._backups(), backups, "what its exit saved is not saved again")
                self.assertEqual(self._queued(), [("claude", "owned_in_progress_dispatch")])
                self._assert_owner_alone_can_resume()

    def test_incident_without_an_exit_backup_stays_refused_and_names_the_gap(self) -> None:
        """DEV-FIX-566894C65FA2F9DD as found: its only copy came later, from a refused lease."""
        self._settled_without_a_seal(trigger=None)
        self._assert_lease_refused_five_times()
        self.assertEqual(self._backups(), 1)
        for _ in range(3):
            self._poll()
        self.assertEqual(self.worker["handoff_recovery_refusal"], "exit_backup_missing")
        self.assertEqual(
            [entry["reason"] for entry in self._activity("worker_handoff_recovery_refused")], ["exit_backup_missing"]
        )
        self.assertEqual((self._block(), self._backups()), (None, 1))
        self.assertFalse(self._lease()[0])
        self.assertEqual((self.worktree / "README.md").read_text(encoding="utf-8"), "owner edit\n")

    def _settled_on_disk(self, *, trigger: str | None, event_pruned: bool = False) -> Any:
        self._settled_without_a_seal(trigger=trigger)
        launches = self._launch_spy()
        if event_pruned:
            (self.root / "event_queue.jsonl").write_text("", encoding="utf-8")
            del self.state["queue"]["events"]["evt-1"]
        runtime_state.save_runtime_state(self.config, self.state)
        return launches

    def _assert_recovered_and_launched_once(self, launches: Any) -> None:
        self.assertEqual([request.reason for _mode, request in launches], ["owned_in_progress_dispatch"])
        self.assertEqual(launches[0][1].metadata["workspace_path"], str(self.worktree))
        self.assertEqual((self._block()["source_run_id"], self._backups()), ("run-1", 1))

    def _assert_left_alone(self, launches: Any) -> None:
        self.assertEqual((self._block(), launches), (None, []))
        self.assertEqual(
            [entry["reason"] for entry in self._activity("worker_handoff_recovery_refused")], ["exit_backup_missing"]
        )

    def test_whole_cycles_judge_a_settled_run_from_the_state_file(self) -> None:
        for trigger, event_pruned in product(("missing_process", None), (False, True)):
            with self.subTest(trigger=trigger, event_pruned=event_pruned):
                self.setUp()
                launches = self._settled_on_disk(trigger=trigger, event_pruned=event_pruned)
                for _ in range(3):
                    self._reload(ready=True)
                if trigger:
                    self._assert_recovered_and_launched_once(launches)
                else:
                    self._assert_left_alone(launches)

    # Reproduced here and not fixable in worker_lifecycle.py: boot seals any failed
    # owner run it finds, whoever wrote the checkout. That is the poll's to judge.
    @unittest.expectedFailure
    def test_boot_does_not_seal_a_settled_run_without_proof(self) -> None:
        launches = self._settled_on_disk(trigger=None)
        self._reload(boot=True, ready=True)
        self._assert_left_alone(launches)

    # Reproduced here and not fixable in worker_lifecycle.py: the state read after a
    # scan drops the settled run, so with ``events.enqueue_runtime_events`` on (off by
    # default) no poll ever judges it. ``load_runtime_state`` has to keep it.
    @unittest.expectedFailure
    def test_whole_cycles_with_a_rescan_recover_a_settled_run(self) -> None:
        launches = self._settled_on_disk(trigger="missing_process")
        for _ in range(3):
            self._reload(ready=True, rescan=True)
        self._assert_recovered_and_launched_once(launches)

    def test_a_proven_deletion_is_recovered(self) -> None:
        self._settled_without_a_seal(trigger=None)
        (self.worktree / "README.md").unlink()
        supervisor.preserve_dead_worker_worktree(
            self.config, self.state, self.worker,
            task={**self.task, "owner": "Codex", "reviewer": "Claude"}, trigger="runner_failed",
        )
        self._poll()
        self.assertEqual((self._block() or {}).get("source_run_id"), "run-1", self.worker.get("handoff_recovery_refusal"))

    def test_settled_run_without_proof_keeps_its_checkout_and_names_what_is_missing(self) -> None:
        def same_second_swap() -> None:
            """Same length, same mtime: no timestamp or count tells it from the run's own bytes."""
            place = self.worktree / "README.md"
            before = place.stat()
            place.write_text("other edit\n", encoding="utf-8")
            os.utime(place, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual((place.stat().st_size, place.stat().st_mtime_ns), (before.st_size, before.st_mtime_ns))

        def restage() -> None:
            blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"], cwd=self.worktree, input=b"another index\n",
                capture_output=True, check=True,
            ).stdout.decode().strip()
            _git_run(self.worktree, "update-index", "--cacheinfo", f"100644,{blob},anchor.txt")

        def backup() -> Path:
            return next((self.root / ".orchestrator" / "worktree-dirt-backups").iterdir())

        def damage() -> None:
            (backup() / "unstaged.patch").write_bytes(b"")

        def edit_manifest() -> None:
            """The saved record is rewritten to describe the new bytes."""
            same_second_swap()
            text = (backup() / "manifest.json").read_text(encoding="utf-8")
            old, new = (hashlib.sha256(data).hexdigest() for data in (b"owner edit\n", b"other edit\n"))
            (backup() / "manifest.json").write_text(text.replace(old, new), encoding="utf-8")

        def pending() -> None:
            approval = {"approval_id": "ap-1", "task_id": self.TASK_ID, "status": "pending"}
            (self.root / "approval_queue.json").write_text(json.dumps({"pending": [approval], "history": []}), encoding="utf-8")

        def other_run(**fields: Any) -> None:
            self.state["workers"]["run-2"] = {
                **json.loads(json.dumps(self.worker)), "run_id": "run-2", "queue_event_id": "evt-2",
                "handoff_recovery_judged": True, **fields,
            }

        def in_flight() -> None:
            sleeper = subprocess.Popen(["sleep", "300"], start_new_session=True)
            self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
            other_run(
                started_at=self._at(-900), status="waiting_approval", child_pid=sleeper.pid,
                runner_status_path=None, runner_status=None, exit_code=None, runner_signal=None,
            )

        def clean() -> None:
            _git_run(self.worktree, "reset", "--quiet", "--hard")

        metadata = lambda: self.worker["request_snapshot"]["metadata"]  # noqa: E731
        lease = lambda: self.state["worker_worktrees"]["leases"][self.TASK_ID]  # noqa: E731
        nothing = lambda: None  # noqa: E731
        saved_late = {"trigger": "boot_handoff_recovery"}
        # None: not this owner's open work at all, so nothing is judged.
        cases = {
            ("another owner", None): lambda: self._set_task(owner="Codex", reviewer="Claude"),
            ("reviewer run", None): lambda: self.worker["request_snapshot"].update(reason="review_ready_dispatch"),
            ("card closed", None): lambda: self._set_task(status="blocked"),
            ("dispatched for another owner", "owner_moved_since_dispatch"): lambda: metadata()["task"].update(owner="Codex"),
            ("writer alive", "writer_alive"): lambda: self.worker.update(child_pid=os.getpid()),
            ("approval pending", "pending_approval"): pending,
            ("event moved", "queue_event_moved"): lambda: self.state["queue"]["events"]["evt-1"].update(run_id="run-9", lease_owner="run-9"),
            ("newer owner run", None): lambda: other_run(started_at=self._at(5)),
            ("owner run without a start", "newer_owner_run"): lambda: other_run(started_at=None),
            ("run in flight", "another_run_in_flight"): in_flight,
            ("no dispatch metadata", "dispatch_workspace_mismatch"): lambda: metadata().pop("workspace_path"),
            ("another branch dispatched", "dispatch_workspace_mismatch"): lambda: metadata().update(workspace_branch="task/OTHER"),
            ("lease gone", "lease_record_missing"): lambda: self.state["worker_worktrees"]["leases"].clear(),
            ("leased again since", "lease_is_not_this_run"): lambda: lease().update(last_queue_event_id="evt-2"),
            ("protection added", "protected_policy_drift"): lambda: self._set_task(protected_paths=["guarded/zone"]),
            ("protection unreadable", "protected_policy_invalid"): lambda: metadata().update(protected_paths="guarded"),
            ("branch moved", "checkout_unverified:wrong_branch"): lambda: _git_run(self.worktree, "checkout", "--quiet", "-b", "other"),
            ("nothing left", "nothing_unsaved"): clean,
            ("never saved", "exit_backup_missing", ("trigger", None)): nothing,
            ("saved after it was settled", "exit_backup_missing", *saved_late.items()): nothing,
            ("saved by a refused lease", "exit_backup_missing", ("trigger", "lease_refused_dirty_worktree")): nothing,
            ("saved for another run", "exit_backup_missing", ("run_id", "run-2")): nothing,
            ("backup damaged", "exit_backup_damaged"): damage,
            ("backup rewritten", "exit_backup_damaged"): edit_manifest,
            ("backup incomplete", "exit_backup_damaged"): lambda: (backup() / "backup_checksums.sha256").unlink(),
            ("head moved", "changed_since_backup:head_sha"): lambda: _git_run(self.worktree, "commit", "--quiet", "-m", "later"),
            ("file added", "changed_since_backup:new.py"): lambda: (self.worktree / "new.py").touch(),
            ("file reverted", "changed_since_backup:README.md"): lambda: _git_run(self.worktree, "checkout", "--", "README.md"),
            ("file deleted", "changed_since_backup:README.md"): lambda: (self.worktree / "README.md").unlink(),
            ("same-second swap", "changed_since_backup:README.md"): same_second_swap,
            ("index swapped", "changed_since_backup:staged.patch"): restage,
            ("made executable", "changed_since_backup:unstaged.patch"): lambda: (self.worktree / "README.md").chmod(0o755),
        }
        passing = {"writer_alive", "pending_approval", "another_run_in_flight"}
        for (name, refusal, *saved), change in cases.items():
            with self.subTest(case=name):
                self.setUp()
                self._settled_without_a_seal(**dict(saved))
                change()
                status = _git_run(self.worktree, "status", "--porcelain")
                board, backups = self.status_file.read_bytes(), self._backups()
                for _ in range(2):
                    self._poll()
                self.assertEqual(self.worker.get("handoff_recovery_refusal"), refusal)
                self.assertEqual((self.worker["status"], self._block(), self._backups()), ("failed", None, backups))
                logged = [entry["reason"] for entry in self._activity("worker_handoff_recovery_refused")]
                self.assertEqual(logged, [] if refusal in {None, "nothing_unsaved"} else [refusal])
                self.assertEqual(_git_run(self.worktree, "status", "--porcelain"), status)
                self.assertEqual(self.status_file.read_bytes(), board)
                self.assertEqual(bool(self.worker.get("handoff_recovery_judged")), refusal is not None and refusal not in passing)

    def test_recovery_waits_for_the_last_writer_and_then_seals(self) -> None:
        self._settled_without_a_seal()
        self.worker["child_pid"] = os.getpid()
        self._poll()
        self.assertIsNone(self._block())
        self.worker["child_pid"] = None
        self._poll()
        self.assertEqual(self._block()["source_run_id"], "run-1")
        self.assertIsNone(self.worker["handoff_recovery_refusal"])


class DispatchFailureDecisionTests(unittest.TestCase):
    def test_only_the_matching_failure_can_be_released(self):
        for status, actor in (("review", "Claude"), ("in_progress", "Codex")):
            with self.subTest(status=status):
                task = dict(id="T", status=status, owner="Codex", reviewer="Claude")
                request = dict(reason="helper_claim_dispatch", metadata={"task": dict(task)})
                worker = dict(task_id="T", agent_id="helper", run_id="failed-1", request_snapshot=request)
                state = {}
                policy = worker_failure_policy
                policy.record_task_failure_streak(state, worker, "test failure", failure_kind="unknown")
                self.assertEqual(policy.pending_dispatch_failure(state, task, actor), "failed-1")
                task["supervisor_retry"] = "older"
                self.assertEqual(policy.pending_dispatch_failure(state, task, actor), "failed-1")
                task["supervisor_retry"] = "failed-1"
                self.assertIsNone(policy.pending_dispatch_failure(state, task, actor))
                policy.record_task_failure_streak(state, dict(worker, run_id="failed-2"), "again")
                self.assertEqual(policy.pending_dispatch_failure(state, task, actor), "failed-2")
                records = policy._task_failure_streak_bucket(state)
                self.assertEqual(list(records.values())[0]["last_reason"], "again")
                replacement = dict(task, reviewer="New", owner="New")
                self.assertIsNone(policy.pending_dispatch_failure(state, replacement, "New"))

    def test_provider_transient_override_and_default(self):
        classify = worker_failure_policy.classify_worker_failure
        self.assertTrue(classify({}, {}, "econnreset")["transient"])
        config = {"providers": {"claude": {"retry": {"transient_error_patterns": ["Resend-After"]}}}}
        self.assertTrue(classify(config, {"provider": "claude"}, "RESEND-AFTER")["transient"])


    def test_failure_receipt_uses_schema_and_survives_incomplete_telemetry(self):
        config = {"schema": {"task_id_field": "key", "reviewer_field": "judge", "assignee_field": "dev"},
                  "ready_dispatcher": {"review_statuses": ["checking"]}}
        policy = worker_failure_policy
        for actor, reason in (("Codex2", "review_ready_dispatch"), ("", "helper_claim_dispatch")):
            with self.subTest(actor=actor):
                task = dict(key="T", status="Checking", judge=actor, dev="Claude")
                request = dict(reason=reason, metadata={"task": task})
                state = {}
                worker = dict(provider="codex", request_snapshot=request, run_id="R")
                policy.record_task_failure_streak(state, worker, "failed", failure_kind="no_progress", config=config)
                del worker["run_id"]
                policy.record_task_failure_streak(state, worker, "detail", config=config)
                self.assertEqual(policy.pending_dispatch_failure(state, task, "helper2", config=config), "R")
                entry, = policy._task_failure_streak_bucket(state).values()
                self.assertEqual(entry["last_failure_kind"], "no_progress")
                policy.clear_task_failure_streak(state, worker=worker, config=config)
                self.assertIsNone(policy.pending_dispatch_failure(state, task, "helper2", config=config))

    def test_nullable_transient_patterns(self):
        result = worker_failure_policy.classify_worker_failure(
            {"worker_retry": {"transient_error_patterns": None}}, {}, "brief error",
        )
        self.assertFalse(result["transient"])

    def test_review_receipt_does_not_consume_a_newer_failure_or_owner_receipt(self):
        for statuses in (None, "review", ["review"]):
            config = {"ready_dispatcher": {"review_statuses": statuses}}
            task = dict(id="T", status="review", owner="Codex", reviewer="Claude")
            state = {}
            policy = worker_failure_policy
            for agent in ("Codex", "Claude"):
                worker = dict(task_id="T", agent_id=agent, run_id=agent+"-failed")
                policy.record_task_failure_streak(state, worker, "failed", config=config)
            self.assertEqual(policy.pending_dispatch_failure(state, task, "slot", config=config), "Claude-failed")
            task["supervisor_retry"] = "Claude-failed"
            worker["run_id"] = "new"
            policy.record_task_failure_streak(state, worker, "new failure", config=config)
            policy.acknowledge_dispatched_retry(state, task, "slot", config=config)
            self.assertEqual(policy.pending_dispatch_failure(state, task, "slot", config=config), "new")
            task["supervisor_retry"] = "new"
            policy.acknowledge_dispatched_retry(state, task, "slot", config=config)
            del task["supervisor_retry"]
            self.assertIsNone(policy.pending_dispatch_failure(state, task, "slot", config=config))
            task["status"] = "todo"
            self.assertEqual(policy.pending_dispatch_failure(state, task, "slot", config=config), "Codex-failed")
